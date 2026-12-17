"""C4' 媒体行插在晚到输入与普通回复之间时，重启只跨越已核验的回复。"""

from contextlib import closing
from dataclasses import replace
from threading import Event
from unittest.mock import Mock

import pytest

from app.capabilities import MEDIA_OUT_IMAGE
from app.media import MediaLibrary
from app.media_service import MediaService
from app.mod_host import OutboundMessage, PENDING_INBOX_KEY
from app.rawlog import RawLogError
from app.session import TurnCoordinator
from tests.test_core import _clock, make_core  # noqa: F401
from tests.test_media_library import _png


WAIT = 5
DETAIL = "甲的普通回复追加故障"


def _rows(core):
    return [(r.msg_id, r.role, r.text, r.media_refs) for r in core.raw_log.read_all()]


@pytest.mark.parametrize("media_count", [1, 2])
@pytest.mark.parametrize("outcome", ["after_write", "before_write", "wrong_text", "success"])
def test_media_interleaved_ordinary_receipt_restart(tmp_path, make_core, monkeypatch, media_count, outcome):
    core = make_core(replies=("甲的回复", "乙的补课", "意外重放"), clock=_clock)
    library = MediaLibrary(tmp_path / "core" / "profiles", clock=_clock)
    refs = (library.import_bytes(_png()).path,)
    envelopes = tuple(OutboundMessage(f"图片{i}", media=refs) for i in range(media_count))
    polling, resume = Event(), Event()
    errors, replies, ends, order = [], [], [], []
    success = outcome == "success"
    matched = success or outcome == "after_write"
    body = "另一条普通发言" if outcome == "wrong_text" else "甲的回复"
    reply_id = 3 + media_count

    class Host:
        media_service = MediaService(
            config=replace(core.config, media=replace(core.config.media, enabled=True),
                           mod_host=replace(core.config.mod_host, enabled=True)),
            registry={MEDIA_OUT_IMAGE: Mock(side_effect=AssertionError("不应生成图片"))},
            library_factory=lambda: library,
        )

        def collect_outbound(self):
            if polling.is_set():
                return ()
            polling.set()
            if not resume.wait(WAIT):
                raise TimeoutError("乙未及时落盘")
            return envelopes

    def gate(turn):
        order.append(("gate", turn.msg_ids))
        return turn.msg_ids == (1,)

    def lifecycle(name, args):
        if name == "on_turn_end":
            ends.append((args[0].msg_ids, args[1]))

    append, chat = core.raw_log.append, core.client.chat
    records = Mock(wraps=core.raw_log._records)
    writes = Mock(wraps=core.store.set_state)
    media_io, commit_io = [], []

    def on_media(text, media):
        order.append(("media", text, media))
        media_io.append((records.call_count, writes.call_count))

    def generate(**kwargs):
        result = chat(**kwargs)
        # 排除构建上下文时的正常读取；从模型返回开始单独计量普通回复提交。
        records.reset_mock()
        writes.reset_mock()
        return result

    def controlled_append(role, text, media_refs=None):
        if role != "assistant" or media_refs:
            return append(role, text, media_refs)
        order.append(("append", text))
        if outcome != "before_write":
            row = append(role, body if outcome == "wrong_text" else text, media_refs)
            if success:
                return row
        raise RawLogError(DETAIL)

    def on_reply(text):
        commit_io.append((records.call_count, writes.call_count))
        replies.append(text)

    expected = [(1, "user", "甲的输入", ()), (2, "user", "乙的输入", ())]
    with monkeypatch.context() as patch, closing(TurnCoordinator(
        core, base_window=0, host=Host(), gate=gate, lifecycle=lifecycle,
        on_outbound_media=on_media, on_error=errors.append, on_reply=on_reply,
    )) as coord:
        assert not coord._pending
        patch.setattr(core.raw_log, "append", controlled_append)
        patch.setattr(core.client, "chat", generate)
        coord.submit("甲的输入")
        try:
            assert polling.wait(WAIT)
            first = core.raw_log.path.read_bytes()
            coord.submit("乙的输入")
            assert not order
            assert _rows(core) == expected
            inputs = core.raw_log.path.read_bytes()
            assert inputs.startswith(first)
            patch.setattr(core.raw_log, "_records", records)
            patch.setattr(core.store, "set_state", writes)
        finally:
            resume.set()
        coord.barrier()
        assert tuple(coord._pending) == (2,)

    assert order == [
        *(("media", msg.text, refs) for msg in envelopes),
        ("gate", (1,)), ("append", "甲的回复"), ("gate", (2,)),
    ]
    assert core.client.calls == 1
    assert errors == ([] if success else [DETAIL])
    assert replies == (["甲的回复"] if success else [])
    assert ends == ([((1,), "甲的回复")] if success else [])
    # 每次正常追加只允许 RawLog.max_msg_id 自身的一次扫描，不预写状态。
    assert media_io == [(i + 1, 0) for i in range(media_count)]
    assert commit_io == ([(1, 0)] if success else [])
    assert core.store.get_state(PENDING_INBOX_KEY) == "2"
    markers = core.store.get_state(f"{PENDING_INBOX_KEY}.proactive_ids")
    assert (markers or "") == (f"{reply_id}:1" if matched else "")
    expected.extend((i, "assistant", msg.text, refs) for i, msg in enumerate(envelopes, 3))
    if outcome != "before_write":
        expected.append((reply_id, "assistant", body, ()))
    assert _rows(core) == expected
    snapshot = core.raw_log.path.read_bytes()
    assert snapshot.startswith(inputs)

    # 媒体不截断恢复；异文普通回复没有回执，必须在此截断。
    recover = outcome != "wrong_text"
    sent = []
    with closing(TurnCoordinator(core, gate=lambda turn: False)) as restored:
        assert tuple(restored._pending) == ((2,) if recover else ())
        assert restored._enqueue_catchup(dispatch=sent.append).result(WAIT) is recover
        assert restored._enqueue_catchup(dispatch=sent.append).result(WAIT) is False
    if recover:
        assert "乙的输入" in core.client.call_log[-1][2]
        expected.append((len(expected) + 1, "assistant", "乙的补课", ()))
    assert _rows(core) == expected
    finished = core.raw_log.path.read_bytes()
    assert finished.startswith(snapshot) if recover else finished == snapshot
    with closing(TurnCoordinator(core, gate=lambda turn: False)) as restarted:
        assert not restarted._pending
        assert restarted._enqueue_catchup(dispatch=sent.append).result(WAIT) is False
    assert sent == ([OutboundMessage("乙的补课")] if recover else [])
    assert core.client.calls == (2 if recover else 1)
    assert core.raw_log.path.read_bytes() == finished
