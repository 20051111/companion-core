"""C6b：先落盘、跨过两条回复才过闸的留言不能被分页移出活动窗口。"""

from contextlib import closing
from dataclasses import replace
from threading import Event
from types import SimpleNamespace

import pytest

from app import memory_pager
from app.config import ModHostCfg
from app.embedder import FakeEmbedder
from app.memory_pager import MemoryPager
from app.mod_host import PENDING_INBOX_KEY, OutboundMessage
from app.session import TurnCoordinator
from tests.test_c6b_pending_restart import _rows, _timeline
from tests.test_core import _clock, make_core  # noqa: F401


WAIT = 5
OLD = "最初的离线留言" + "旧" * 50
ANSWERED, PENDING, LATER = "留言甲", "留言乙", "留言丙"
FIRST, ORDINARY, RECOVERED = "旧留言补答", "普通回合答复", "重启后补答"


@pytest.fixture
def small_window(make_core, tmp_path, monkeypatch):
    # 每字一个 token，不依赖本机分词器缓存；切点选择、归档和游标提交走真实分页器。
    monkeypatch.setattr(memory_pager, "_encoding", lambda _: SimpleNamespace(encode=lambda text: text))
    core = make_core(replies=(FIRST, ORDINARY, RECOVERED), clock=_clock)
    core.config = replace(
        core.config,
        paths=replace(core.config.paths, memory_dir=str(tmp_path)),
        window=replace(core.config.window, hard_limit_tokens=50, evict_target_tokens=20),
    )
    core.pager = MemoryPager(
        raw_log=core.raw_log, store=core.store, embedder=FakeEmbedder(8), client=core.purify_client,
        config=core.config, clock=_clock, purify_instruction="测试提纯", probe=lambda: False,
    )
    # Only the pager's persisted-floor guard is open; coordinator gating remains unchanged.
    core.pager._config = replace(
        core.pager._config,
        mod_host=ModHostCfg(enabled=True, gate_enabled=True, inject_enabled=True),
    )
    return core


def _cross_replies(core, monkeypatch, sent, *, force):
    entered, release = Event(), Event()
    gated, errors = [], []
    chat = core.client.chat

    def blocked_chat(**kwargs):
        entered.set()
        if not release.wait(WAIT):
            raise TimeoutError("补课生成未获放行")
        return chat(**kwargs)

    def gate(turn):
        gated.append(turn.text)
        return turn.text == ANSWERED

    def on_reply(text):
        # 普通回复已提交、自动分页尚未开始，此时丙让唯一候选切点落在乙之后。
        if not force and text == ORDINARY:
            coord.submit(LATER)

    with monkeypatch.context() as patch:
        patch.setattr(core.client, "chat", blocked_chat)
        with closing(TurnCoordinator(
            core, base_window=0, gate=gate, on_reply=on_reply, on_error=errors.append,
        )) as coord:
            coord.submit(OLD)
            coord.barrier()
            assert core.store.get_state(PENDING_INBOX_KEY) == "1"
            future = coord._enqueue_catchup(dispatch=sent.append)
            try:
                assert entered.wait(WAIT)
                coord.submit(ANSWERED)
                coord.submit(PENDING)
                assert gated == [OLD] and not future.done()
                assert _rows(core) == [("user", text) for text in (OLD, ANSWERED, PENDING)]
                prefix = core.raw_log.path.read_bytes()
            finally:
                release.set()
            assert future.result(WAIT) is True
            coord.barrier()
            if force:
                # 独立验证强制分页：普通回复自动分页时还没有 assistant → user 切点。
                coord.submit(LATER)
                coord.barrier()
                assert core.evict(force=True).skipped

    assert not errors and gated == [OLD, ANSWERED, PENDING, LATER]
    assert core.raw_log.path.read_bytes().startswith(prefix)
    assert sent == [OutboundMessage(FIRST)]
    assert core.store.get_state(PENDING_INBOX_KEY) == "3"


@pytest.mark.parametrize("force", [False, True], ids=["automatic", "forced"])
def test_paging_preserves_crossed_inputs_until_catchup(small_window, monkeypatch, force):
    core = small_window
    sent = []
    _cross_replies(core, monkeypatch, sent, force=force)
    expected = [
        ("user", OLD), ("user", ANSWERED), ("user", PENDING),
        ("assistant", FIRST), ("assistant", ORDINARY), ("user", LATER),
    ]
    assert _rows(core) == expected
    before = core.raw_log.path.read_bytes()
    assert core.store.get_active_cursor() == 0
    assert core.pager.window_tokens() >= core.config.window.hard_limit_tokens

    with closing(TurnCoordinator(core, base_window=0, gate=lambda turn: True)) as restored:
        # 重建协调器后仍需保护乙，不能只在原队列存活时阻止分页。
        assert core.evict(force=force).skipped
        assert core.purify_client.calls == 0
        cursor = core.store.get_active_cursor()
        assert cursor == 0
        window = core.raw_log.active_window(cursor)
        assert [(row.role, row.text) for row in window] == expected
        assert restored._enqueue_catchup(dispatch=sent.append).result(WAIT) is True
        assert core.store.get_state(PENDING_INBOX_KEY) == "0"
        assert restored._enqueue_catchup(dispatch=sent.append).result(WAIT) is False

        # 清零后同一窗口的唯一真实切点必须重新可用，不能用永久关闭分页来保护积压。
        candidate = core.pager.find_boundary(window)
        assert candidate is not None and candidate.cut_msg_id == 5
        result = core.evict(force=force)
        assert not result.skipped and result.evicted_count == 5
        assert core.store.get_active_cursor() == candidate.cut_msg_id
        assert [row.text for row in core.raw_log.active_window(candidate.cut_msg_id)] == [LATER, RECOVERED]
        assert core.purify_client.calls == 1

    with closing(TurnCoordinator(core, base_window=0, gate=lambda turn: True)) as restarted:
        assert restarted._enqueue_catchup(dispatch=sent.append).result(WAIT) is False
    assert core.client.calls == 3
    timeline = _timeline(core.client.call_log[-1][2])
    assert timeline.count(PENDING) == timeline.count(LATER) == 1
    assert timeline.index(PENDING) < timeline.index(LATER)
    assert all(text not in timeline for text in (OLD, ANSWERED, FIRST, ORDINARY))
    assert sent == [OutboundMessage(FIRST), OutboundMessage(RECOVERED)]
    assert core.raw_log.path.read_bytes().startswith(before)
    assert _rows(core) == [*expected, ("assistant", RECOVERED)]


@pytest.mark.parametrize("gated", [False, True], ids=["no-gate", "empty-inbox"])
def test_ordinary_turns_still_page_without_pending_inputs(small_window, gated):
    core = small_window
    gate = (lambda turn: True) if gated else None
    with closing(TurnCoordinator(core, base_window=0, gate=gate)) as coord:
        coord.submit(OLD)
        coord.barrier()
        assert core.pager.should_evict() and core.store.get_active_cursor() == 0
        prefix = core.raw_log.path.read_bytes()
        coord.submit(LATER)
        coord.barrier()
        assert core.store.get_active_cursor() == 2
        assert core.purify_client.calls == 1
        assert [row.text for row in core.raw_log.active_window(2)] == [LATER, ORDINARY]
    assert core.raw_log.path.read_bytes().startswith(prefix)
    assert _rows(core) == [("user", OLD), ("assistant", FIRST), ("user", LATER), ("assistant", ORDINARY)]
