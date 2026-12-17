"""无晚到输入时，补课追加抛错也只能凭本次回复的完整回执确认积压。"""

import logging
from contextlib import closing

import pytest

from app.mod_host import OutboundMessage
from app.rawlog import RawLogError
from app.session import TurnCoordinator
from tests.test_core import _clock, make_core  # noqa: F401


WAIT = 5


def _rows(core):
    return [(row.msg_id, row.role, row.text) for row in core.raw_log.read_all()]


@pytest.mark.parametrize("failure", ["after_write", "before_write", "wrong_text"])
def test_catchup_append_error_requires_matching_receipt(make_core, monkeypatch, caplog, failure):
    core = make_core(replies=("首次补答", "重试补答", "意外重放"), clock=_clock)
    sent, errors, attempts = [], [], []
    append = core.raw_log.append
    detail = "私密写入故障详情"

    def failing_append(role, text, media_refs=None):
        if role != "assistant":
            return append(role, text, media_refs)
        attempts.append(text)
        if failure == "after_write":
            append(role, text, media_refs)
        elif failure == "wrong_text":
            # ID、角色、附件均匹配，只有正文不属于本次补课。
            append(role, "另一条发言", media_refs)
        raise RawLogError(detail)

    with closing(TurnCoordinator(
        core, base_window=0, gate=lambda turn: False, on_error=errors.append,
    )) as coord:
        coord.submit("离线留言")
        coord.barrier()
        expected = [(1, "user", "离线留言")]
        assert _rows(core) == expected
        assert core.client.calls == 0
        original = core.raw_log.path.read_bytes()

        with monkeypatch.context() as patch, caplog.at_level(logging.WARNING):
            patch.setattr(core.raw_log, "append", failing_append)
            assert coord._enqueue_catchup(dispatch=sent.append).result(WAIT) is False

        assert attempts == ["首次补答"]
        assert core.client.calls == 1
        assert sent == errors == []
        reports = [record for record in caplog.records if record.levelno >= logging.WARNING]
        assert [record.getMessage() for record in reports] == ["Host turn commit failed"]
        assert reports[0].exc_info is None
        assert detail not in caplog.text
        if failure == "after_write":
            expected.append((2, "assistant", "首次补答"))
        elif failure == "wrong_text":
            expected.append((2, "assistant", "另一条发言"))
        assert _rows(core) == expected
        after_error = core.raw_log.path.read_bytes()
        assert after_error.startswith(original)

        needs_retry = failure != "after_write"
        assert coord._enqueue_catchup(dispatch=sent.append).result(WAIT) is needs_retry
        if needs_retry:
            assert "离线留言" in core.client.call_log[-1][2]
            expected.append((len(expected) + 1, "assistant", "重试补答"))
        assert coord._enqueue_catchup(dispatch=sent.append).result(WAIT) is False
        assert _rows(core) == expected
        finished = core.raw_log.path.read_bytes()
        if needs_retry:
            assert finished.startswith(after_error)
        else:
            assert finished == after_error

    with closing(TurnCoordinator(core, gate=lambda turn: False, on_error=errors.append)) as restored:
        assert restored._enqueue_catchup(dispatch=sent.append).result(WAIT) is False
    assert core.client.calls == (2 if needs_retry else 1)
    assert sent == ([OutboundMessage("重试补答")] if needs_retry else [])
    assert not errors
    assert core.raw_log.path.read_bytes() == finished
