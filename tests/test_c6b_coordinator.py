"""C6b：用真实协调器和 tmp_path 下的离线 core 验证宿主回合串行化。"""

import logging
from contextlib import closing, contextmanager
from datetime import datetime
from threading import Event
from unittest.mock import Mock
from zoneinfo import ZoneInfo

import pytest

from app.host_turn import HostTurnRequest
from app.llm import LLMError
from app.mod_host import PENDING_INBOX_KEY, OutboundMessage
from app.session import TurnCoordinator
from tests.test_core import _clock, make_core  # noqa: F401


WAIT = 5
SCENE = "  custom/场景:42  "


def _rows(core):
    return [(row.role, row.text) for row in core.raw_log.read_all()]


@contextmanager
def _backlog(core, monkeypatch, *, restart=False, window=0, **callbacks):
    core.raw_log.append("user", "明天再聊？")
    core.raw_log.append("assistant", "晚安，明天见")
    awake = Event()
    saved = Event()
    write = core.store.set_state

    def record(key, value):
        write(key, value)
        if key == "pending_inbox" and value == "3":
            saved.set()

    def start():
        return TurnCoordinator(core, base_window=window, gate=lambda turn: awake.is_set(), **callbacks)

    coordinator = start()
    try:
        with monkeypatch.context() as patch:
            patch.setattr(core.store, "set_state", record)
            for text in ("留言甲", "留言乙"):
                saved.clear()
                coordinator.submit(text)
                coordinator.flush()
                assert saved.wait(WAIT), "闸门未保存首条未回复消息的水位"
        assert core.client.calls == 0
        assert core.store.get_state("pending_inbox") == "3"
        awake.set()
        if restart:
            coordinator.close()
            coordinator = start()
        yield coordinator
    finally:
        coordinator.close()


@pytest.mark.parametrize("restart", [False, True], ids=["live", "restored"])
def test_wake_without_new_input_consumes_backlog_once(make_core, monkeypatch, restart):
    core = make_core(replies=("收到两条留言",), clock=_clock)
    sent = []
    with _backlog(core, monkeypatch, restart=restart) as coordinator:
        before = core.raw_log.path.read_bytes()
        assert coordinator._enqueue_catchup(scene=SCENE, dispatch=sent.append).result(WAIT) is True
        assert core.store.get_state("pending_inbox") == "0"
        assert coordinator._enqueue_catchup(dispatch=sent.append).result(WAIT) is False
    assert sent == [OutboundMessage("收到两条留言", (), SCENE)]
    assert core.raw_log.path.read_bytes().startswith(before)
    assert _rows(core) == [
        ("user", "明天再聊？"), ("assistant", "晚安，明天见"),
        ("user", "留言甲"), ("user", "留言乙"), ("assistant", "收到两条留言"),
    ]
    assert core.client.calls == 1
    _, history, dynamic = core.client.call_log[0]
    assert history[-1] == {"role": "assistant", "text": "晚安，明天见"}
    stamp = datetime.fromtimestamp(_clock(), ZoneInfo(core.config.timezone))
    assert dynamic.count(f"本地时间：{stamp:%Y-%m-%d %H:%M}") == 2
    assert dynamic.index("&lt;catchup_timeline&gt;") < dynamic.index("留言甲") < dynamic.index("留言乙")


@pytest.mark.parametrize("interleaved", [False, True], ids=["one-proactive", "multiple-interleaved"])
def test_restart_restores_unanswered_users_across_proactive_text(make_core, monkeypatch, interleaved):
    proactive = ["主动甲", "主动乙"] if interleaved else ["主动甲"]
    core = make_core(replies=(*proactive, "统一补答"), clock=_clock)
    sent = []
    expected = [("user", "留言甲"), ("assistant", "主动甲")]
    with closing(TurnCoordinator(core, base_window=0, gate=lambda turn: False)) as coordinator:
        for text in proactive:
            coordinator.submit("留言" + text[-1])
            coordinator.barrier()
            assert coordinator._enqueue_proactive("内部提醒", dispatch=sent.append).result(WAIT) is True
            assert core.store.get_state("pending_inbox") == "1"
        if interleaved:
            coordinator.submit("留言丙")
            coordinator.barrier()
            expected.extend([("user", "留言乙"), ("assistant", "主动乙"), ("user", "留言丙")])
    assert _rows(core) == expected
    assert core.store.get_state("pending_inbox") == "1"
    before = core.raw_log.path.read_bytes()
    generate = Mock(wraps=core._generate_host_turn)
    monkeypatch.setattr(core, "_generate_host_turn", generate)
    with closing(TurnCoordinator(core, gate=lambda turn: True)) as restored:
        assert restored._enqueue_catchup(dispatch=sent.append).result(WAIT) is True
        assert core.store.get_state("pending_inbox") == "0"
        assert restored._enqueue_catchup(dispatch=sent.append).result(WAIT) is False
    with closing(TurnCoordinator(core, gate=lambda turn: True)) as restarted:
        assert restarted._enqueue_catchup(dispatch=sent.append).result(WAIT) is False
    generate.assert_called_once()
    ids = (1, 3, 5) if interleaved else (1,)
    assert generate.call_args.args[0] == HostTurnRequest(pending_ids=ids)
    dynamic = core.client.call_log[-1][2]
    timeline = dynamic.split("&lt;catchup_timeline&gt;", 1)[1].split("&lt;/catchup_timeline&gt;", 1)[0]
    users = [text for role, text in expected if role == "user"]
    assert all(timeline.count(text) == 1 for text in users)
    assert sorted(users, key=timeline.index) == users
    assert all(text not in timeline for text in proactive)
    assert sent == [OutboundMessage(text) for text in (*proactive, "统一补答")]
    assert core.client.calls == len(proactive) + 1
    assert core.raw_log.path.read_bytes().startswith(before)
    assert _rows(core) == [*expected, ("assistant", "统一补答")]
    assert core.store.get_state("pending_inbox") == "0"


def test_restart_does_not_replay_stale_watermark_across_real_reply(make_core, monkeypatch):
    core = make_core(replies=("已经一起答过",), clock=_clock)
    replies = []
    with _backlog(core, monkeypatch, on_reply=replies.append) as coordinator:
        coordinator.submit("再补一句")
        coordinator.barrier()
    assert replies == ["已经一起答过"]
    assert _rows(core)[-1] == ("assistant", "已经一起答过")
    assert core.store.get_state("pending_inbox") == "0"
    # 模拟回复已落盘，但持久水位仍停在旧值。
    core.store.set_state("pending_inbox", "3")
    before = core.raw_log.path.read_bytes()
    sent = []
    with closing(TurnCoordinator(core, gate=lambda turn: True)) as restored:
        assert restored._enqueue_catchup(dispatch=sent.append).result(WAIT) is False
    assert not sent and core.client.calls == 1
    assert core.raw_log.path.read_bytes() == before


@pytest.mark.parametrize("window", [0, 2], ids=["legacy", "debounce"])
def test_submit_during_catchup_preserves_snapshot_and_fifo(make_core, monkeypatch, window):
    expected = ["答甲", "答乙"] if not window else ["合并回答"]
    core = make_core(replies=("补课回答", *expected), clock=_clock)
    entered, release, finished = Event(), Event(), Event()
    requests, sent, replies, turns, errors = [], [], [], [], []
    generate = core._generate_host_turn

    def blocked(request, **kwargs):
        requests.append(request)
        entered.set()
        if not release.wait(WAIT):
            raise TimeoutError("补课生成未获放行")
        return generate(request, **kwargs)

    def received(text):
        replies.append(text)
        if len(replies) == len(expected):
            finished.set()

    monkeypatch.setattr(core, "_generate_host_turn", blocked)
    with _backlog(core, monkeypatch, window=window, on_reply=received, on_error=errors.append,
                  inject=lambda turn: turns.append(turn) or ()) as coordinator:
        future = coordinator._enqueue_catchup(scene=SCENE, dispatch=sent.append)
        try:
            assert entered.wait(WAIT)
            coordinator.submit("新消息甲")
            coordinator.submit("新消息乙")
            coordinator.flush()
            assert not future.done()
            assert core.store.get_state("pending_inbox") == "3"
            assert core.client.calls == 0
            assert not sent and not replies
        finally:
            release.set()
        assert future.result(WAIT) is True
        assert finished.wait(WAIT), errors
    assert not errors
    assert requests == [HostTurnRequest(pending_ids=(3, 4), scene=SCENE)]
    assert sent == [OutboundMessage("补课回答", (), SCENE)]
    assert replies == expected
    assert core.client.calls == 1 + len(expected)
    _, history, dynamic = core.client.call_log[0]
    assert "新消息" not in dynamic + "".join(item["text"] for item in history)
    assert [(turn.msg_ids, turn.text) for turn in turns] == (
        [((5,), "新消息甲"), ((6,), "新消息乙")] if not window else [((5, 6), "新消息甲\n新消息乙")]
    )
    assert _rows(core)[2:] == [
        ("user", "留言甲"), ("user", "留言乙"), ("user", "新消息甲"), ("user", "新消息乙"),
        ("assistant", "补课回答"), *(("assistant", reply) for reply in expected),
    ]
    assert core.store.get_state("pending_inbox") == "0"


def test_empty_catchup_is_silent_and_does_not_persist(make_core, monkeypatch, caplog):
    core = make_core(clock=_clock)
    core.raw_log.append("assistant", "已有历史")
    before = core.raw_log.path.read_bytes()
    write = Mock(wraps=core.store.set_state)
    monkeypatch.setattr(core.store, "set_state", write)
    # 关闭态零额外 IO：既不得多写 system_state，也不得为「找积压」多读 raw_logs。
    scan_all = Mock(wraps=core.raw_log.read_all)
    scan_max = Mock(wraps=core.raw_log.max_msg_id)
    monkeypatch.setattr(core.raw_log, "read_all", scan_all)
    monkeypatch.setattr(core.raw_log, "max_msg_id", scan_max)
    sent = []
    with closing(TurnCoordinator(core, gate=lambda turn: True)) as coordinator:
        caplog.clear()
        with caplog.at_level(logging.DEBUG):
            assert coordinator._enqueue_catchup(dispatch=sent.append).result(WAIT) is False
    assert not caplog.records
    assert core.client.calls == 0 and not sent
    write.assert_not_called()
    scan_all.assert_not_called()
    scan_max.assert_not_called()
    assert core.raw_log.path.read_bytes() == before


def test_closed_state_ordinary_turn_writes_no_inbox_state(make_core, monkeypatch):
    """无积压、无宿主请求时，普通回合不得写 system_state，也不得留下任何积压痕迹。"""
    core = make_core(replies=("普通回复",), clock=_clock)
    write = Mock(wraps=core.store.set_state)
    monkeypatch.setattr(core.store, "set_state", write)
    replies, errors = [], []
    with closing(TurnCoordinator(
        core, base_window=0, gate=lambda turn: True, on_reply=replies.append, on_error=errors.append,
    )) as coordinator:
        coordinator.submit("普通输入")
        coordinator.barrier()
        assert coordinator._pending == {}
        assert coordinator._pending_max == 0
        assert coordinator._pending_crossings == {}
        assert not coordinator._host_jobs
    assert not errors
    assert replies == ["普通回复"]
    assert _rows(core) == [("user", "普通输入"), ("assistant", "普通回复")]
    assert core.client.calls == 1
    # 关闭态零额外写：水位与跨越标记一个字节都没写。
    write.assert_not_called()
    assert core.store.get_state(PENDING_INBOX_KEY) in (None, "", "0")
    assert core.store.get_state(f"{PENDING_INBOX_KEY}.proactive_ids") in (None, "")


def test_model_failure_keeps_backlog_for_retry(make_core, monkeypatch, caplog):
    core = make_core(replies=("重试成功",), clock=_clock)
    sent = []
    with _backlog(core, monkeypatch) as coordinator:
        before = core.raw_log.path.read_bytes()
        caplog.clear()
        with monkeypatch.context() as patch:
            fail = Mock(side_effect=LLMError("offline model failure"))
            patch.setattr(core.client, "chat", fail)
            assert coordinator._enqueue_catchup(dispatch=sent.append).result(WAIT) is False
        fail.assert_called_once()
        warnings = [r for r in caplog.records if r.levelno >= logging.WARNING]
        assert len(warnings) == 1
        # 失败隔离：恰一条脱敏日志，不带异常栈，也不泄露模型侧错误细节。
        assert warnings[0].getMessage() == "Host turn generation failed"
        assert warnings[0].exc_info is None
        assert "offline model failure" not in caplog.text
        assert not sent and core.raw_log.path.read_bytes() == before
        assert core.store.get_state("pending_inbox") == "3"
        assert coordinator._enqueue_catchup(dispatch=sent.append).result(WAIT) is True
    assert sent == [OutboundMessage("重试成功")]
    assert core.store.get_state("pending_inbox") == "0"
    assert _rows(core)[2:] == [("user", "留言甲"), ("user", "留言乙"), ("assistant", "重试成功")]


def test_passive_turn_still_carries_pending_once(make_core, monkeypatch):
    core = make_core(replies=("一起答",), clock=_clock)
    finished = Event()
    turns = []
    with _backlog(core, monkeypatch, inject=lambda turn: turns.append(turn) or (),
                  on_reply=lambda text: finished.set()) as coordinator:
        coordinator.submit("新输入")
        assert finished.wait(WAIT)
        assert coordinator._enqueue_catchup().result(WAIT) is False
    turn, = turns
    assert turn.msg_ids == (3, 4, 5) and turn.text == "留言甲\n留言乙\n新输入"
    assert core.client.calls == 1
    assert core.store.get_state("pending_inbox") == "0"
    assert _rows(core)[2:] == [
        ("user", "留言甲"), ("user", "留言乙"), ("user", "新输入"), ("assistant", "一起答"),
    ]


def test_dispatch_failure_is_reported_once_and_worker_still_replies(make_core, caplog):
    core = make_core(replies=("主动发言", "普通回复"), clock=_clock)
    failed = Mock(side_effect=RuntimeError("dispatch failed"))
    finished = Event()
    with closing(TurnCoordinator(core, base_window=0, on_reply=lambda text: finished.set())) as coordinator:
        caplog.clear()
        assert coordinator._enqueue_proactive("内部提醒", dispatch=failed).result(WAIT) is False
        failed.assert_called_once_with(OutboundMessage("主动发言"))
        assert len([r for r in caplog.records if r.levelno >= logging.WARNING]) == 1
        coordinator.submit("普通输入")
        assert finished.wait(WAIT)
    assert _rows(core) == [("assistant", "主动发言"), ("user", "普通输入"), ("assistant", "普通回复")]


def test_proactive_without_gate_or_pending_dispatches_committed_envelope(make_core):
    core = make_core(replies=("主动|||开口",), clock=_clock)
    brief = "仅本轮内部提醒"
    sent = []

    def dispatch(message):
        sent.append((message, _rows(core)))

    with closing(TurnCoordinator(core)) as coordinator:
        assert coordinator._enqueue_proactive(brief, scene=SCENE, dispatch=dispatch).result(WAIT) is True
    assert sent == [(OutboundMessage("主动|||开口", (), SCENE), [("assistant", "主动|||开口")])]
    assert _rows(core) == [("assistant", "主动|||开口")]
    (header, history, dynamic), = core.client.call_log
    assert not history and brief not in header and dynamic.count(brief) == 1
