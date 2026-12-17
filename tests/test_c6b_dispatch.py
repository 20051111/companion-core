"""C6b Stage 3：宿主回合在协调器单工作线程上的串行调度、积压冲刷与出站包裹。

只断言调度层契约：``_enqueue_proactive(brief, *, scene='', dispatch=None)`` 与
``_enqueue_catchup(*, scene='', dispatch=None)`` 均返回 ``Future[bool]``，宿主回合
只落一条 assistant 行、绝不调用 ``ingest_user``、绝不进静态头；失败时 Future 解析为
``False`` 并只留一条脱敏日志，主链路照常工作；未触发宿主请求时普通链路逐字节不变。
"""

import logging
import threading
from concurrent.futures import Future
from contextlib import contextmanager
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import Mock
from xml.sax.saxutils import escape
from zoneinfo import ZoneInfo

import pytest

from app.llm import LLMError
from app.mod_host import PENDING_INBOX_KEY, OutboundMessage
from app.rawlog import RawLogError
from app.session import TurnCoordinator
from tests.test_session import (  # noqa: F401
    BlockingClient, RecordingClient, _background, _build_core, _clock, _wait_for,
)


BRIEF = "本轮私有简报 <提醒> & 近况"
SCENE = "  Scene/原样:Z  "
HOST_REPLY = "宿主回复"
PROACTIVE_REPLY = "主动回复"
ORDINARY_REPLY = "普通回复"
FAREWELL = "晚安，明天见"


@contextmanager
def _session(tmp_path, replies, *, name="session", client_type=RecordingClient,
             base_window=0.05, gate=None, **extra):
    root = tmp_path / name
    root.mkdir()
    users, seen, errors = [], [], []
    with _build_core(root, replies, client_type=client_type) as core:
        coordinator = TurnCoordinator(
            core, base_window=base_window, gate=gate,
            on_user_message=users.append, on_reply=seen.append, on_error=errors.append,
            **extra,
        )
        try:
            yield SimpleNamespace(
                core=core, coordinator=coordinator, users=users, replies=seen, errors=errors,
            )
        finally:
            release = getattr(core.client, "release", None)
            if release is not None:
                release.set()
            _wait_for(coordinator.close)


def _rows(core):
    return [(row.role, row.text, row.media_refs) for row in core.raw_log.read_all()]


def _ids(core):
    return [row.msg_id for row in core.raw_log.read_all()]


def _dispatched(dispatch):
    """取出唯一一次派发收到的完整出站包裹（位置参数或关键字参数皆可）。"""
    assert dispatch.call_count == 1
    call = dispatch.call_args
    assert len(call.args) + len(call.kwargs) == 1
    return call.args[0] if call.args else next(iter(call.kwargs.values()))


def _watermark(core):
    return int(core.store.get_state(PENDING_INBOX_KEY) or 0)


def _backlog(session, *texts):
    """用关闭的闸门把若干用户行压进 pending_inbox，并返回它们的 msg_id。"""
    coordinator = session.coordinator
    ids = []
    for text in texts:
        coordinator.submit(text)
        _wait_for(coordinator.barrier)
        ids.append(session.core.raw_log.read_all()[-1].msg_id)
    return tuple(ids)


def test_proactive_runs_without_backlog_and_never_fakes_a_user_row(tmp_path, monkeypatch, caplog):
    with _session(tmp_path, (PROACTIVE_REPLY, ORDINARY_REPLY)) as session:
        core, coordinator = session.core, session.coordinator
        core.raw_log.append("user", "明天聊吗")
        core.raw_log.append("assistant", FAREWELL)
        before = core.raw_log.path.read_bytes()
        ingest = Mock(wraps=core.ingest_user)
        monkeypatch.setattr(core, "ingest_user", ingest)
        caplog.clear()

        future = coordinator._enqueue_proactive(BRIEF, scene=SCENE)
        assert isinstance(future, Future)
        assert future.result(timeout=5) is True
        assert future.exception() is None

        ingest.assert_not_called()
        assert session.users == [] and session.errors == []
        assert core.raw_log.path.read_bytes().startswith(before)
        assert _rows(core) == [
            ("user", "明天聊吗", ()), ("assistant", FAREWELL, ()),
            ("assistant", PROACTIVE_REPLY, ()),
        ]
        assert _ids(core) == [1, 2, 3]
        assert session.replies == [PROACTIVE_REPLY]
        assert not coordinator._pending and _watermark(core) == 0

        header, history, dynamic = core.client.call_log[-1]
        assert header == core.context_builder.system_instruction
        assert BRIEF not in header and SCENE.strip() not in header
        assert dynamic.count(escape(BRIEF)) == 1
        assert "catchup_timeline" not in dynamic
        assert SCENE.strip() not in dynamic
        assert [item["role"] for item in history] == ["user", "assistant"]
        assert "明天聊吗" in history[0]["text"]
        assert history[1]["text"] == FAREWELL
        assert not [record for record in caplog.records if record.levelno >= logging.WARNING]


def test_proactive_dispatch_receives_full_envelope_and_is_sent_once(tmp_path, monkeypatch):
    dispatch = Mock()
    media_sink = Mock()
    with _session(tmp_path, (PROACTIVE_REPLY,), on_outbound_media=media_sink) as session:
        core, coordinator = session.core, session.coordinator
        ingest = Mock(wraps=core.ingest_user)
        monkeypatch.setattr(core, "ingest_user", ingest)

        assert coordinator._enqueue_proactive(
            BRIEF, scene=SCENE, dispatch=dispatch,
        ).result(timeout=5) is True

        message = _dispatched(dispatch)
        assert isinstance(message, OutboundMessage)
        assert message.text == PROACTIVE_REPLY
        assert type(message.media) is tuple and message.media == ()
        assert message.scene == SCENE  # 场景性质标记原样透传，不解释不裁剪
        # 指定 dispatch 时不得再走默认出口，也不重复落盘。
        assert session.replies == [] and session.users == []
        media_sink.assert_not_called()
        ingest.assert_not_called()
        assert _rows(core) == [("assistant", PROACTIVE_REPLY, ())]


def test_catchup_builds_timestamped_timeline_without_rewriting_user_rows(
    tmp_path, monkeypatch, caplog,
):
    awake = threading.Event()
    with _session(
        tmp_path, (HOST_REPLY, ORDINARY_REPLY), gate=lambda _: awake.is_set(),
    ) as session:
        core, coordinator = session.core, session.coordinator
        core.raw_log.append("user", "先聊到这")
        core.raw_log.append("assistant", FAREWELL)
        pending = _backlog(session, "离线留言一", "离线留言二")
        assert pending == (3, 4)
        assert tuple(coordinator._pending) == pending
        assert _watermark(core) == 3
        before = core.raw_log.path.read_bytes()
        ingest = Mock(wraps=core.ingest_user)
        monkeypatch.setattr(core, "ingest_user", ingest)
        caplog.clear()

        # 补课入口不需要任何主动简报，也不依赖闸门状态。
        assert coordinator._enqueue_catchup(scene=SCENE).result(timeout=5) is True

        ingest.assert_not_called()
        assert core.raw_log.path.read_bytes().startswith(before)
        assert _rows(core) == [
            ("user", "先聊到这", ()), ("assistant", FAREWELL, ()),
            ("user", "离线留言一", ()), ("user", "离线留言二", ()),
            ("assistant", HOST_REPLY, ()),
        ]
        assert _ids(core) == [1, 2, 3, 4, 5]
        assert session.replies == [HOST_REPLY] and session.users == ["离线留言一", "离线留言二"]

        header, history, dynamic = core.client.call_log[-1]
        assert header == core.context_builder.system_instruction
        assert "catchup_timeline" in dynamic
        stamp = f"{datetime.fromtimestamp(_clock(), ZoneInfo(core.config.timezone)):%Y-%m-%d %H:%M}"
        assert dynamic.count(stamp) >= 2
        assert dynamic.count("离线留言一") == 1 and dynamic.count("离线留言二") == 1
        # 道别上下文留在上文历史里，积压行只在时间线出现一次。
        assert [item["role"] for item in history] == ["user", "assistant"]
        assert "先聊到这" in history[0]["text"]
        assert history[1]["text"] == FAREWELL
        assert all("离线留言" not in item["text"] for item in history)
        assert not coordinator._pending and _watermark(core) == 0
        assert not [record for record in caplog.records if record.levelno >= logging.WARNING]


def test_catchup_dispatch_carries_scene_and_empty_media_slot(tmp_path):
    awake = threading.Event()
    dispatch = Mock()
    with _session(
        tmp_path, (HOST_REPLY,), gate=lambda _: awake.is_set(), on_outbound_media=Mock(),
    ) as session:
        core, coordinator = session.core, session.coordinator
        _backlog(session, "离线留言")
        assert coordinator._enqueue_catchup(scene=SCENE, dispatch=dispatch).result(timeout=5) is True

        message = _dispatched(dispatch)
        assert isinstance(message, OutboundMessage)
        assert (message.text, message.media, message.scene) == (HOST_REPLY, (), SCENE)
        assert session.replies == []
        assert _rows(core) == [("user", "离线留言", ()), ("assistant", HOST_REPLY, ())]
        assert not coordinator._pending and _watermark(core) == 0


def test_catchup_queues_new_messages_in_order_without_loss(tmp_path):
    awake = threading.Event()
    with _session(
        tmp_path, (HOST_REPLY, ORDINARY_REPLY), client_type=BlockingClient,
        base_window=5.0, gate=lambda _: awake.is_set(),
    ) as session:
        core, coordinator = session.core, session.coordinator
        _backlog(session, "离线留言")
        assert tuple(coordinator._pending) == (1,)
        awake.set()

        future = coordinator._enqueue_catchup()
        assert core.client.started.wait(5), "补课回合未开始"
        queued = _background(lambda: (coordinator.submit("新一"), coordinator.submit("新二")))
        core.client.release.set()
        assert future.result(timeout=5) is True
        queued.result(timeout=5)
        _wait_for(coordinator.barrier)

        rows = _rows(core)
        assert [row for row in rows if row[0] == "user"] == [
            ("user", "离线留言", ()), ("user", "新一", ()), ("user", "新二", ()),
        ]
        assert [row for row in rows if row[0] == "assistant"] == [
            ("assistant", HOST_REPLY, ()), ("assistant", ORDINARY_REPLY, ()),
        ]
        assert _ids(core) == list(range(1, len(rows) + 1))
        assert session.replies == [HOST_REPLY, ORDINARY_REPLY]

        catchup_call, ordinary_call = core.client.call_log
        assert "新一" not in catchup_call[2] and "新二" not in catchup_call[2]
        assert all("新一" not in item["text"] and "新二" not in item["text"] for item in catchup_call[1])
        _, history, dynamic = ordinary_call
        assert any(item["role"] == "user" and "新一" in item["text"] for item in history)
        assert dynamic.splitlines()[-1] == "新二"
        prompt = "\n".join([item["text"] for item in history] + [dynamic])
        assert prompt.count("新一") == prompt.count("新二") == 1
        assert prompt.index("新一") < prompt.index("新二")


def test_proactive_and_catchup_stay_independent(tmp_path):
    awake = threading.Event()
    with _session(
        tmp_path, (PROACTIVE_REPLY, HOST_REPLY), gate=lambda _: awake.is_set(),
    ) as session:
        core, coordinator = session.core, session.coordinator
        _backlog(session, "离线留言")
        assert tuple(coordinator._pending) == (1,)

        # 主动开口不需要积压，也不许消耗或清空积压。
        assert coordinator._enqueue_proactive(BRIEF).result(timeout=5) is True
        assert tuple(coordinator._pending) == (1,)
        assert _watermark(core) == 1
        # 补课不需要任何简报。
        assert coordinator._enqueue_catchup().result(timeout=5) is True
        assert not coordinator._pending and _watermark(core) == 0

        assert _rows(core) == [
            ("user", "离线留言", ()), ("assistant", PROACTIVE_REPLY, ()),
            ("assistant", HOST_REPLY, ()),
        ]
        proactive_call, catchup_call = core.client.call_log
        assert "catchup_timeline" not in proactive_call[2]
        assert escape(BRIEF) in proactive_call[2]
        assert "catchup_timeline" in catchup_call[2]
        assert escape(BRIEF) not in catchup_call[2]


def test_catchup_without_backlog_starts_no_turn(tmp_path, monkeypatch):
    with _session(tmp_path, (HOST_REPLY,)) as session:
        core, coordinator = session.core, session.coordinator
        path = core.raw_log.path
        before = path.read_bytes() if path.exists() else None
        ingest = Mock(wraps=core.ingest_user)
        monkeypatch.setattr(core, "ingest_user", ingest)

        assert coordinator._enqueue_catchup(scene=SCENE).result(timeout=5) is False

        ingest.assert_not_called()
        assert core.client.calls == 0
        after = path.read_bytes() if path.exists() else None
        assert after == before
        if before is None:
            assert not path.exists()
        assert session.users == [] and session.replies == [] and session.errors == []


@pytest.mark.parametrize("failure", ["model", "commit", "dispatch"])
def test_host_failure_returns_false_logs_once_and_keeps_main_chain_alive(
    failure, tmp_path, monkeypatch, caplog,
):
    awake = threading.Event()
    secret = "sk-" + "private" * 5
    # 主模型失败时宿主回合不消耗假客户端的任何一条回复，普通回合拿到的仍是普通回复。
    replies = (ORDINARY_REPLY, ORDINARY_REPLY) if failure == "model" else (HOST_REPLY, ORDINARY_REPLY)
    with _session(tmp_path, replies, gate=lambda _: awake.is_set()) as session:
        core, coordinator = session.core, session.coordinator
        _backlog(session, "离线留言")
        assert tuple(coordinator._pending) == (1,)
        awake.set()
        dispatch = None
        state = {"done": False}
        caplog.clear()

        if failure == "model":
            original_chat = core.client.chat

            def chat(**kwargs):
                if not state["done"]:
                    state["done"] = True
                    raise LLMError("model failed " + secret)
                return original_chat(**kwargs)

            monkeypatch.setattr(core.client, "chat", chat)
        elif failure == "commit":
            original_append = core.raw_log.append

            def append(role, text, media_refs=None):
                if role == "assistant" and not state["done"]:
                    state["done"] = True
                    raise RawLogError("append failed " + secret)
                return original_append(role, text, media_refs=media_refs)

            monkeypatch.setattr(core.raw_log, "append", append)
        else:
            dispatch = Mock(side_effect=RuntimeError("dispatch failed " + secret))

        future = coordinator._enqueue_catchup(scene=SCENE, dispatch=dispatch)
        assert future.result(timeout=5) is False
        assert future.exception() is None

        records = [record for record in caplog.records if record.levelno >= logging.WARNING]
        assert len(records) == 1
        assert records[0].name.startswith("app.")
        assert secret not in caplog.text
        assert secret not in core.raw_log.path.read_text(encoding="utf-8")
        assert session.errors == []

        if failure == "dispatch":
            # 已提交的积压不重复落盘、不重放。
            assert _rows(core) == [("user", "离线留言", ()), ("assistant", HOST_REPLY, ())]
            assert dispatch.call_count == 1
            assert not coordinator._pending and _watermark(core) == 0
            head = [("user", "离线留言", ()), ("assistant", HOST_REPLY, ())]
        else:
            # 没答出去的积压不能被悄悄丢弃。
            assert _rows(core) == [("user", "离线留言", ())]
            assert tuple(coordinator._pending) == (1,)
            assert _watermark(core) == 1
            head = [("user", "离线留言", ())]

        coordinator.submit("普通输入")
        _wait_for(coordinator.barrier)
        assert session.replies == [ORDINARY_REPLY]
        assert session.errors == []
        assert _rows(core) == head + [("user", "普通输入", ()), ("assistant", ORDINARY_REPLY, ())]
        assert [row for row in _rows(core) if row[1] == "离线留言"] == [("user", "离线留言", ())]


@pytest.mark.parametrize("mode", ["barrier", "abort", "close"])
def test_host_request_terminates_under_barrier_abort_and_close(mode, tmp_path):
    with _session(tmp_path, (HOST_REPLY, ORDINARY_REPLY), client_type=BlockingClient) as session:
        core, coordinator = session.core, session.coordinator
        future = coordinator._enqueue_proactive(BRIEF, scene=SCENE)
        assert isinstance(future, Future)
        assert core.client.started.wait(5), "宿主回合未开始"

        action = {
            "barrier": coordinator.barrier,
            "abort": lambda: coordinator.barrier(abort=True),
            "close": coordinator.close,
        }[mode]
        pending = _background(action)
        core.client.release.set()

        assert isinstance(future.result(timeout=5), bool)
        assert future.exception() is None
        pending.result(timeout=5)

        rows = _rows(core)
        assert [row for row in rows if row[0] == "user"] == []
        assert len([row for row in rows if row[0] == "assistant"]) <= 1
        assert core.client.calls == 1


def test_ordinary_chain_is_unchanged_when_no_host_request_is_enqueued(tmp_path, caplog):
    results = []
    for name in ("baseline", "actual"):
        root = tmp_path / name
        root.mkdir()
        with _build_core(root, (ORDINARY_REPLY,)) as core:
            users, replies, errors = [], [], []
            coordinator = TurnCoordinator(
                core, base_window=0.05,
                on_user_message=users.append, on_reply=replies.append, on_error=errors.append,
            )
            try:
                caplog.clear()
                coordinator.submit("普通输入")
                _wait_for(coordinator.barrier)
                assert not coordinator._pending
                results.append((
                    core.raw_log.path.read_bytes(), core.client.call_log,
                    users, replies, errors, core.store.get_state(PENDING_INBOX_KEY),
                ))
                assert not caplog.records
            finally:
                _wait_for(coordinator.close)
    assert results[0] == results[1]
    raw, call_log, users, replies, errors, watermark = results[0]
    assert users == ["普通输入"] and replies == [ORDINARY_REPLY] and errors == []
    assert watermark is None
    assert b"catchup_timeline" not in raw
    assert len(call_log) == 1
    assert escape(BRIEF) not in call_log[0][2] and BRIEF not in call_log[0][0]


# --- 空补课请求穿插的基线对照（无积压时的空请求必须无副作用） -------------------------

STALE_REPLY = "过期回复"
MERGE_FIRST = "甲"
MERGE_SECOND = "乙"


def _run_debounce_interleave(tmp_path, name, *, with_empty_catchup, caplog):
    """固定时钟下跑同一条「甲、（空补课）、乙」序列，返回可逐项比较的观测结果。

    窗口用 ``base_window=5.0`` 打开，再由 ``barrier()`` 显式冲刷，因此合批与不拆轮完全由
    调度逻辑决定，不依赖任何 sleep 猜时序。
    """
    root = tmp_path / name
    root.mkdir()
    with _build_core(root, (ORDINARY_REPLY, ORDINARY_REPLY)) as core:
        users, replies, errors = [], [], []
        dispatch = Mock()
        coordinator = TurnCoordinator(
            core, base_window=5.0,
            on_user_message=users.append, on_reply=replies.append, on_error=errors.append,
        )
        try:
            coordinator.submit(MERGE_FIRST)
            before = core.raw_log.path.read_bytes()
            caplog.clear()
            if with_empty_catchup:
                future = coordinator._enqueue_catchup(scene=SCENE, dispatch=dispatch)
                assert isinstance(future, Future)
                # 确定无积压：立即可判定为 False，且不派发、不写盘、不留告警。
                assert future.result(timeout=5) is False
                assert future.exception() is None
                assert core.raw_log.path.read_bytes() == before
                assert dispatch.call_count == 0
                assert not [r for r in caplog.records if r.levelno >= logging.WARNING]
            coordinator.submit(MERGE_SECOND)
            _wait_for(coordinator.barrier)
            return SimpleNamespace(
                calls=core.client.calls,
                call_log=list(core.client.call_log),
                users=list(users), replies=list(replies), errors=list(errors),
                raw=core.raw_log.path.read_bytes(),
                rows=_rows(core), ids=_ids(core),
                dispatch_calls=dispatch.call_count,
                watermark=core.store.get_state(PENDING_INBOX_KEY),
            )
        finally:
            _wait_for(coordinator.close)


def test_empty_catchup_between_submits_matches_baseline_and_merges_one_turn(tmp_path, caplog):
    baseline = _run_debounce_interleave(
        tmp_path, "baseline", with_empty_catchup=False, caplog=caplog,
    )
    actual = _run_debounce_interleave(
        tmp_path, "actual", with_empty_catchup=True, caplog=caplog,
    )

    # 空补课不得给批次设边界：甲乙仍合成一轮，只调用一次主模型。
    assert actual.calls == baseline.calls == 1
    assert actual.replies == baseline.replies == [ORDINARY_REPLY]
    assert actual.users == baseline.users == [MERGE_FIRST, MERGE_SECOND]
    assert actual.errors == baseline.errors == []
    assert actual.raw == baseline.raw
    assert actual.call_log == baseline.call_log
    assert actual.rows == baseline.rows == [
        ("user", MERGE_FIRST, ()), ("user", MERGE_SECOND, ()),
        ("assistant", ORDINARY_REPLY, ()),
    ]
    assert actual.ids == baseline.ids == [1, 2, 3]
    assert actual.dispatch_calls == 0
    assert actual.watermark is None
    assert b"catchup_timeline" not in actual.raw

    # 按 history 与动态区的既有分工：前一条进历史，最后一条进动态区，各出现一次且有序。
    _, history, dynamic = actual.call_log[-1]
    assert any(item["role"] == "user" and MERGE_FIRST in item["text"] for item in history)
    assert dynamic.splitlines()[-1] == MERGE_SECOND
    prompt = "\n".join([item["text"] for item in history] + [dynamic])
    assert prompt.count(MERGE_FIRST) == prompt.count(MERGE_SECOND) == 1
    assert prompt.index(MERGE_FIRST) < prompt.index(MERGE_SECOND)


def test_empty_catchup_during_in_flight_turn_keeps_cooperative_cancellation(tmp_path, caplog):
    with _session(
        tmp_path, (STALE_REPLY, ORDINARY_REPLY), client_type=BlockingClient, base_window=0.05,
    ) as session:
        core, coordinator = session.core, session.coordinator
        dispatch = Mock()
        coordinator.submit(MERGE_FIRST)
        assert core.client.started.wait(5), "普通回合未开始"
        caplog.clear()

        future = coordinator._enqueue_catchup(scene=SCENE, dispatch=dispatch)
        assert isinstance(future, Future)
        coordinator.submit(MERGE_SECOND)
        core.client.release.set()

        assert future.result(timeout=5) is False
        assert future.exception() is None
        _wait_for(coordinator.barrier)

        # 空补课不得禁止新输入取消旧生成：过期回复绝不提交。
        assert dispatch.call_count == 0
        assert core.client.calls == 2
        assert session.errors == []
        assert session.users == [MERGE_FIRST, MERGE_SECOND]
        assert session.replies == [ORDINARY_REPLY]
        assert _rows(core) == [
            ("user", MERGE_FIRST, ()), ("user", MERGE_SECOND, ()),
            ("assistant", ORDINARY_REPLY, ()),
        ]
        assert _ids(core) == [1, 2, 3]
        assert core.store.get_state(PENDING_INBOX_KEY) is None
        assert not [r for r in caplog.records if r.levelno >= logging.WARNING]


# --- CC-04 边界回归补齐（主动开口回合） -------------------------------------------


def test_each_proactive_turn_only_carries_its_own_brief(tmp_path, monkeypatch):
    """简报仅当次生效：第二次主动开口不得看到第一次的简报，且两次都不伪造 user 行。"""
    first, second = "第一次内部简报", "第二次内部简报"
    with _session(tmp_path, (PROACTIVE_REPLY, HOST_REPLY)) as session:
        core, coordinator = session.core, session.coordinator
        core.raw_log.append("user", "明天聊吗")
        core.raw_log.append("assistant", FAREWELL)
        ingest = Mock(wraps=core.ingest_user)
        monkeypatch.setattr(core, "ingest_user", ingest)

        assert coordinator._enqueue_proactive(first, scene=SCENE).result(timeout=5) is True
        assert coordinator._enqueue_proactive(second, scene=SCENE).result(timeout=5) is True

        ingest.assert_not_called()
        assert session.users == [] and session.errors == []
        assert session.replies == [PROACTIVE_REPLY, HOST_REPLY]
        assert _rows(core) == [
            ("user", "明天聊吗", ()), ("assistant", FAREWELL, ()),
            ("assistant", PROACTIVE_REPLY, ()), ("assistant", HOST_REPLY, ()),
        ]
        assert _ids(core) == [1, 2, 3, 4]
        raw_text = core.raw_log.path.read_text(encoding="utf-8")
        assert first not in raw_text and second not in raw_text

        first_call, second_call = core.client.call_log
        for header, _, _ in (first_call, second_call):
            assert header == core.context_builder.system_instruction
            assert first not in header and second not in header
        # 每次只注入自己那一条简报，且只出现在动态段。
        assert first_call[2].count(first) == 1 and second not in first_call[2]
        assert second_call[2].count(second) == 1 and first not in second_call[2]
        assert all(second not in item["text"] for item in first_call[1])
        assert all(first not in item["text"] for item in second_call[1])
        # 第二次主动开口看得到第一次的正式发言（真实历史），但看不到它的简报。
        assert [item["role"] for item in second_call[1]] == ["user", "assistant", "assistant"]
        assert second_call[1][-1]["text"] == PROACTIVE_REPLY


def test_dispatch_returning_false_reports_once_and_keeps_one_committed_row(tmp_path, caplog):
    """出站端被调用但返回 False：只报一次、只落一条 assistant 行，主链路照常。"""
    dispatch = Mock(return_value=False)
    with _session(tmp_path, (PROACTIVE_REPLY, ORDINARY_REPLY)) as session:
        core, coordinator = session.core, session.coordinator
        caplog.clear()

        assert coordinator._enqueue_proactive(
            BRIEF, scene=SCENE, dispatch=dispatch,
        ).result(timeout=5) is False

        records = [record for record in caplog.records if record.levelno >= logging.WARNING]
        assert len(records) == 1
        assert records[0].name.startswith("app.")
        assert BRIEF not in caplog.text and SCENE.strip() not in caplog.text

        message = _dispatched(dispatch)
        assert isinstance(message, OutboundMessage)
        assert (message.text, message.media, message.scene) == (PROACTIVE_REPLY, (), SCENE)
        # 已落盘的主动发言不重放、不补 user 行，也不因出站失败而撤回。
        assert _rows(core) == [("assistant", PROACTIVE_REPLY, ())]
        assert session.users == [] and session.replies == [] and session.errors == []

        coordinator.submit("普通输入")
        _wait_for(coordinator.barrier)
        assert session.replies == [ORDINARY_REPLY]
        assert session.errors == []
        assert _rows(core) == [
            ("assistant", PROACTIVE_REPLY, ()), ("user", "普通输入", ()),
            ("assistant", ORDINARY_REPLY, ()),
        ]


def test_abort_during_host_generation_leaves_no_half_row(tmp_path):
    """中止信号在生成期间置位：宿主回合不得留下任何半成品行，也不得派发。"""
    with _session(
        tmp_path, (HOST_REPLY, ORDINARY_REPLY), client_type=BlockingClient,
    ) as session:
        core, coordinator = session.core, session.coordinator
        path = core.raw_log.path
        dispatch = Mock()
        future = coordinator._enqueue_proactive(BRIEF, scene=SCENE, dispatch=dispatch)
        assert core.client.started.wait(5), "宿主回合未开始"
        before = path.read_bytes() if path.exists() else None

        cancel = coordinator._cancel
        assert cancel is not None
        abort = _background(lambda: coordinator.barrier(abort=True))
        # 先确定取消已置位，再放行模型：取消与提交的先后不靠 sleep 猜。
        assert cancel.wait(5), "中止未置位取消信号"
        core.client.release.set()

        assert future.result(timeout=5) is False
        assert future.exception() is None
        abort.result(timeout=5)

        assert dispatch.call_count == 0
        assert core.client.calls == 1
        assert session.users == [] and session.replies == [] and session.errors == []
        after = path.read_bytes() if path.exists() else None
        assert after == before
        assert _rows(core) == []
