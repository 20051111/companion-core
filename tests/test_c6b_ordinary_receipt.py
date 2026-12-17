"""普通回合带旧积压或晚到输入：区分追加回执与重启时的历史边界。"""

from contextlib import closing, contextmanager
from threading import Event
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from app.mod_host import OutboundMessage, PENDING_INBOX_KEY
from app.rawlog import RawLogError
from app.session import TurnCoordinator
from tests.test_core import _clock, make_core  # noqa: F401


WAIT = 5
DETAIL = "普通回复追加故障"


def _rows(core):
    rows = core.raw_log.read_all()
    assert all(not row.media_refs for row in rows)
    return [(row.msg_id, row.role, row.text) for row in rows]


@pytest.fixture(params=["after_write", "before_write", "wrong_text", "success"])
def outcome(request):
    return request.param


@contextmanager
def _ordinary_turn(make_core, monkeypatch, outcome):
    core = make_core(replies=("普通回复", "第二次回复", "意外重放"), clock=_clock)
    errors, replies, ends, prompts, attempts = [], [], [], [], []
    allowed = False
    append = core.raw_log.append

    def inject(turn):
        prompts.append((turn.msg_ids, turn.text))
        return ()

    def lifecycle(name, args):
        if name == "on_turn_end":
            ends.append((args[0].msg_ids, args[1]))

    def controlled_append(role, text, media_refs=None):
        if role != "assistant":
            return append(role, text, media_refs)
        attempts.append(text)
        if outcome != "before_write":
            body = "另一条普通发言" if outcome == "wrong_text" else text
            row = append(role, body, media_refs)
            if outcome == "success":
                return row
        raise RawLogError(DETAIL)

    with closing(TurnCoordinator(
        core, base_window=0, gate=lambda turn: allowed, inject=inject, lifecycle=lifecycle,
        on_error=errors.append, on_reply=replies.append,
    )) as coord:
        coord.submit("旧留言")
        coord.barrier()
        expected = [(1, "user", "旧留言")]
        assert _rows(core) == expected
        assert core.client.calls == 0
        original = core.raw_log.path.read_bytes()

        allowed = True
        with monkeypatch.context() as patch:
            patch.setattr(core.raw_log, "append", controlled_append)
            coord.submit("新输入")
            coord.barrier()

        assert prompts == [((1, 2), "旧留言\n新输入")]
        assert attempts == ["普通回复"]
        assert core.client.calls == 1
        success = outcome == "success"
        assert errors == ([] if success else [DETAIL])
        assert replies == (["普通回复"] if success else [])
        assert ends == ([((2,), "普通回复")] if success else [])
        expected.append((2, "user", "新输入"))
        if outcome != "before_write":
            expected.append((3, "assistant", "另一条普通发言" if outcome == "wrong_text" else "普通回复"))
        assert _rows(core) == expected
        snapshot = core.raw_log.path.read_bytes()
        assert snapshot.startswith(original)
        assert not core.store.get_state(f"{PENDING_INBOX_KEY}.proactive_ids")
        yield SimpleNamespace(
            coord=coord, core=core, expected=expected, snapshot=snapshot,
            prompts=prompts, replies=replies, ends=ends,
        )
    assert errors == ([] if success else [DETAIL])


def _catchup(coord, core, pending_ids):
    sent = []
    calls = core.client.calls
    assert tuple(coord._pending) == pending_ids
    assert coord._enqueue_catchup(dispatch=sent.append).result(WAIT) is bool(pending_ids)
    assert coord._enqueue_catchup(dispatch=sent.append).result(WAIT) is False
    assert core.client.calls == calls + bool(pending_ids)
    assert sent == ([OutboundMessage("第二次回复")] if pending_ids else [])
    if pending_ids:
        timeline = core.client.call_log[-1][2]
        assert "旧留言" in timeline
        if 2 in pending_ids:
            assert timeline.index("旧留言") < timeline.index("新输入")


def test_ordinary_receipt_live_retry(make_core, monkeypatch, outcome):
    with _ordinary_turn(make_core, monkeypatch, outcome) as scene:
        core, expected = scene.core, scene.expected
        retry = outcome in ("before_write", "wrong_text")
        _catchup(scene.coord, core, (1,) if retry else ())
        if retry:
            expected.append((len(expected) + 1, "assistant", "第二次回复"))
            assert scene.replies == scene.ends == []
        else:
            assert core.raw_log.path.read_bytes() == scene.snapshot
            # 历史里仍有旧留言；以注入钩子的本轮输入判断是否重复合并。
            scene.coord.submit("下一条")
            scene.coord.barrier()
            assert scene.prompts[1:] == [((4,), "下一条")]
            assert scene.replies == (["普通回复"] if outcome == "success" else []) + ["第二次回复"]
            assert scene.ends == ([((2,), "普通回复")] if outcome == "success" else []) + [((4,), "第二次回复")]
            expected.extend([(4, "user", "下一条"), (5, "assistant", "第二次回复")])
        assert _rows(core) == expected
        finished = core.raw_log.path.read_bytes()
        assert finished.startswith(scene.snapshot)

    with closing(TurnCoordinator(core, gate=lambda turn: False)) as restored:
        _catchup(restored, core, ())
    assert core.client.calls == 2
    assert core.raw_log.path.read_bytes() == finished


def test_ordinary_receipt_direct_restart(make_core, monkeypatch, outcome):
    with _ordinary_turn(make_core, monkeypatch, outcome) as scene:
        core, expected = scene.core, scene.expected

    # 写前失败留下两条未答输入；正文不匹配虽不能确认本次追加，仍是普通回复边界。
    recover = outcome == "before_write"
    with closing(TurnCoordinator(core, gate=lambda turn: False)) as restored:
        _catchup(restored, core, (1, 2) if recover else ())
    if recover:
        expected.append((3, "assistant", "第二次回复"))
        assert core.raw_log.path.read_bytes().startswith(scene.snapshot)
    else:
        assert core.raw_log.path.read_bytes() == scene.snapshot
    assert _rows(core) == expected
    assert core.client.calls == (2 if recover else 1)


def test_ordinary_receipt_interleaved_restart(make_core, monkeypatch, outcome):
    core = make_core(replies=("甲的回复", "乙的补课", "意外重放"), clock=_clock)
    generating, resume = Event(), Event()
    errors, replies, ends, order = [], [], [], []
    chat, append = core.client.chat, core.raw_log.append
    records = Mock(wraps=core.raw_log._records)
    writes = Mock(wraps=core.store.set_state)
    commit_io = []
    success = outcome == "success"
    matched = success or outcome == "after_write"
    body = "另一条普通发言" if outcome == "wrong_text" else "甲的回复"

    def gate(turn):
        order.append(("gate", turn.msg_ids))
        return turn.msg_ids == (1,)

    def blocked_chat(**kwargs):
        generating.set()
        if not resume.wait(WAIT):
            raise TimeoutError("乙未及时落盘")
        return chat(**kwargs)

    def controlled_append(role, text, media_refs=None):
        if role != "assistant":
            return append(role, text, media_refs)
        order.append(("append", text))
        if outcome != "before_write":
            row = append(role, body if outcome == "wrong_text" else text, media_refs)
            if success:
                return row
        raise RawLogError(DETAIL)

    def on_reply(text):
        # 在 pager 和乙的拒收持久化之前截取提交阶段 IO。
        commit_io.append((records.call_count, writes.call_count))
        replies.append(text)

    def lifecycle(name, args):
        if name == "on_turn_end":
            ends.append((args[0].msg_ids, args[1]))

    expected = [(1, "user", "甲的输入"), (2, "user", "乙的输入")]
    with monkeypatch.context() as patch, closing(TurnCoordinator(
        core, base_window=0, gate=gate, lifecycle=lifecycle,
        on_error=errors.append, on_reply=on_reply,
    )) as coord:
        patch.setattr(core.client, "chat", blocked_chat)
        patch.setattr(core.raw_log, "append", controlled_append)
        coord.submit("甲的输入")
        try:
            assert generating.wait(WAIT)
            first = core.raw_log.path.read_bytes()
            coord.submit("乙的输入")
            assert order == [("gate", (1,))]
            assert _rows(core) == expected
            inputs = core.raw_log.path.read_bytes()
            assert inputs.startswith(first)
            patch.setattr(core.raw_log, "_records", records)
            patch.setattr(core.store, "set_state", writes)
        finally:
            resume.set()
        coord.barrier()
        assert tuple(coord._pending) == (2,)

    assert order == [("gate", (1,)), ("append", "甲的回复"), ("gate", (2,))]
    assert core.client.calls == 1
    assert errors == ([] if success else [DETAIL])
    assert replies == (["甲的回复"] if success else [])
    assert ends == ([((1,), "甲的回复")] if success else [])
    # RawLog.append 自身通过 max_msg_id 扫描一次，不应另扫回执或预写水位。
    assert commit_io == ([(1, 0)] if success else [])
    assert core.store.get_state(PENDING_INBOX_KEY) == "2"
    markers = core.store.get_state(f"{PENDING_INBOX_KEY}.proactive_ids")
    assert (markers or "") == ("3:1" if matched else "")
    if outcome != "before_write":
        expected.append((3, "assistant", body))
    assert _rows(core) == expected
    snapshot = core.raw_log.path.read_bytes()
    assert snapshot.startswith(inputs)

    # 写前失败没有回复边界；异文则是真实的普通回复，不能跨过它恢复乙。
    recover = outcome != "wrong_text"
    sent = []
    with closing(TurnCoordinator(core, gate=lambda turn: False)) as restored:
        assert tuple(restored._pending) == ((2,) if recover else ())
        assert restored._enqueue_catchup(dispatch=sent.append).result(WAIT) is recover
        assert restored._enqueue_catchup(dispatch=sent.append).result(WAIT) is False
    if recover:
        assert "乙的输入" in core.client.call_log[-1][2]
        expected.append((len(expected) + 1, "assistant", "乙的补课"))
    assert _rows(core) == expected
    finished = core.raw_log.path.read_bytes()
    assert finished.startswith(snapshot)
    with closing(TurnCoordinator(core, gate=lambda turn: False)) as restarted:
        assert not restarted._pending
        assert restarted._enqueue_catchup(dispatch=sent.append).result(WAIT) is False
    assert sent == ([OutboundMessage("乙的补课")] if recover else [])
    assert core.client.calls == (2 if recover else 1)
    assert core.raw_log.path.read_bytes() == finished
