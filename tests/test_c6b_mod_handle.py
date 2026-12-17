"""CC-02 / CC-04：真实 Mod 经宿主句柄触发主动回合的生产链路验收。

临时 Mod 由真实 ``ModHost`` 加载并执行 ``bind_host_turn(handle)``；测试只从
Mod 持有的公开句柄发起请求，不直调协调器的私有入队方法。全部模型、存储和
日志均使用 Fake 与 ``tmp_path``，不访问真实网络、模型、embedding 或生产数据。
"""

import logging
import sys
import threading
from contextlib import contextmanager
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import Mock
from xml.sax.saxutils import escape

import pytest

from app.host_turn import (
    HOST_TURN_FAILED,
    HOST_TURN_OK,
    HOST_TURN_REJECTED,
    HostTurnOutcome,
    HostTurnRequest,
)
from app.llm import LLMError
from app.mod_host import HostTurnHandle, ModHost, PENDING_INBOX_KEY
from app.session import TurnCoordinator
from tests.test_c4_host_media import local_mods  # noqa: F401
from tests.test_session import (  # noqa: F401
    BlockingClient,
    RecordingClient,
    _build_core,
    _wait_for,
)


WAIT = 5
BRIEF = "本轮私有简报 <提醒> & 近况"
SCENE = "  Scene/原样:Z  "
CATCHUP_REPLY = "连贯补答积压"
PROACTIVE_REPLY = "按完整人设主动开口"
ORDINARY_REPLY = "普通链路照常回复"

_PROBE = '''
from app.mod_host import GATE_SLEEPING, GateSignal

handle = None
sleeping = False
gate_turns = []


def bind_host_turn(value):
    global handle
    handle = value


def gate_signal(turn):
    gate_turns.append(turn)
    return GateSignal(GATE_SLEEPING) if sleeping else None
'''


@contextmanager
def _session(tmp_path, local_mods, replies, *, client_type=RecordingClient, base_window=0.05):
    """构造真实声明加载、真实句柄注入、真实协调器注册的完整离线链路。"""
    root = tmp_path / "core"
    root.mkdir()
    local_mods("probe", _PROBE)
    users, sent, errors = [], [], []
    # 与 ModHost(tmp_path, ...) 同根，确保声明目录 tmp_path/config/mods 真实存在。
    with _build_core(tmp_path, replies, client_type=client_type) as core:
        core.config = replace(
            core.config,
            mod_host=replace(
                core.config.mod_host, enabled=True, gate_enabled=True, inject_enabled=True,
            ),
        )
        host = ModHost(tmp_path, core.config)
        coordinator = None
        try:
            mod = sys.modules["mods.probe"]
            coordinator = TurnCoordinator(
                core,
                base_window=base_window,
                host=host,
                gate=host.gate_decision,
                inject=host.collect_dynamic_blocks,
                on_user_message=users.append,
                on_reply=sent.append,
                on_error=errors.append,
            )
            assert set(host.mods()) == {"probe"}
            assert isinstance(mod.handle, HostTurnHandle)
            yield SimpleNamespace(
                core=core,
                host=host,
                mod=mod,
                coordinator=coordinator,
                users=users,
                replies=sent,
                errors=errors,
            )
        finally:
            release = getattr(core.client, "release", None)
            if release is not None:
                release.set()
            if coordinator is not None:
                _wait_for(coordinator.close)
            host.close()


def _rows(core):
    return [(row.role, row.text, row.media_refs) for row in core.raw_log.read_all()]


def _backlog(session, *texts):
    """通过真实 Mod 的 sleeping GateSignal 留下持久化 pending_inbox 积压。"""
    session.mod.sleeping = True
    ids = []
    for text in texts:
        session.coordinator.submit(text)
        _wait_for(session.coordinator.barrier)
        ids.append(session.core.raw_log.read_all()[-1].msg_id)
    assert session.core.client.calls == 0
    assert session.core.store.get_state(PENDING_INBOX_KEY) == str(ids[0])
    return tuple(ids)


def test_mod_handle_requests_real_catchup_without_forging_user_or_rewriting_log(
    tmp_path, local_mods, monkeypatch, caplog,
):
    with _session(tmp_path, local_mods, (CATCHUP_REPLY,)) as session:
        core, coordinator, mod = session.core, session.coordinator, session.mod
        pending = _backlog(session, "离线留言一", "离线留言二")
        before = core.raw_log.path.read_bytes()
        ingest = Mock(wraps=core.ingest_user)
        generate = Mock(wraps=core._generate_host_turn)
        monkeypatch.setattr(core, "ingest_user", ingest)
        monkeypatch.setattr(core, "_generate_host_turn", generate)
        caplog.clear()

        # 唯一的触发入口：真实 Mod 模块保存的公开宿主句柄。
        outcome = mod.handle.request_catchup(scene=SCENE).result(timeout=WAIT)

        assert outcome == HostTurnOutcome(HOST_TURN_OK)
        assert outcome.status == HOST_TURN_OK
        generate.assert_called_once()
        request = generate.call_args.args[0]
        assert request == HostTurnRequest(pending_ids=pending, scene=SCENE)
        ingest.assert_not_called()
        assert session.users == ["离线留言一", "离线留言二"]
        assert session.errors == []
        assert core.raw_log.path.read_bytes().startswith(before)
        assert _rows(core) == [
            ("user", "离线留言一", ()),
            ("user", "离线留言二", ()),
            ("assistant", CATCHUP_REPLY, ()),
        ]
        assert [row.msg_id for row in core.raw_log.read_all()] == [1, 2, 3]
        assert session.replies == [CATCHUP_REPLY]
        assert not coordinator._pending
        assert core.store.get_state(PENDING_INBOX_KEY) == "0"

        header, history, dynamic = core.client.call_log[-1]
        assert header == core.context_builder.system_instruction
        assert "catchup_timeline" in dynamic
        assert dynamic.count("离线留言一") == dynamic.count("离线留言二") == 1
        assert SCENE.strip() not in header and SCENE.strip() not in dynamic
        assert not history
        assert not [record for record in caplog.records if record.levelno >= logging.WARNING]


def test_mod_handle_proactive_brief_is_dynamic_only_and_replies_on_active_endpoint(
    tmp_path, local_mods, monkeypatch,
):
    with _session(tmp_path, local_mods, (PROACTIVE_REPLY,)) as session:
        core, mod = session.core, session.mod
        core.raw_log.append("user", "既有问题")
        core.raw_log.append("assistant", "既有回答")
        before = core.raw_log.path.read_bytes()
        ingest = Mock(wraps=core.ingest_user)
        monkeypatch.setattr(core, "ingest_user", ingest)

        outcome = mod.handle.request_proactive(BRIEF, scene=SCENE).result(timeout=WAIT)

        assert outcome.status == HOST_TURN_OK
        ingest.assert_not_called()
        assert core.raw_log.path.read_bytes().startswith(before)
        assert _rows(core) == [
            ("user", "既有问题", ()),
            ("assistant", "既有回答", ()),
            ("assistant", PROACTIVE_REPLY, ()),
        ]
        assert session.users == [] and session.errors == []
        assert session.replies == [PROACTIVE_REPLY]
        assert BRIEF not in core.raw_log.path.read_text(encoding="utf-8")

        header, history, dynamic = core.client.call_log[-1]
        assert header.encode("utf-8") == core.context_builder.system_instruction.encode("utf-8")
        assert BRIEF not in header and SCENE.strip() not in header
        assert dynamic.count(escape(BRIEF)) == 1
        assert "catchup_timeline" not in dynamic
        assert SCENE.strip() not in dynamic
        assert [item["role"] for item in history] == ["user", "assistant"]
        assert history[-1]["text"] == "既有回答"


def test_proactive_crosses_sleeping_gate_without_flushing_backlog(
    tmp_path, local_mods, monkeypatch,
):
    with _session(tmp_path, local_mods, (PROACTIVE_REPLY,)) as session:
        core, coordinator, mod = session.core, session.coordinator, session.mod
        pending = _backlog(session, "睡眠期间留言一", "睡眠期间留言二")
        gate_calls = len(mod.gate_turns)
        ingest = Mock(wraps=core.ingest_user)
        generate = Mock(wraps=core._generate_host_turn)
        commit = Mock(wraps=coordinator._commit_with_inbox)
        monkeypatch.setattr(core, "ingest_user", ingest)
        monkeypatch.setattr(core, "_generate_host_turn", generate)
        monkeypatch.setattr(coordinator, "_commit_with_inbox", commit)

        # 闸门仍返回 sleeping：强托付只生成、落盘并分发当前这一条。
        assert mod.sleeping is True
        outcome = mod.handle.request_proactive(BRIEF).result(timeout=WAIT)

        assert outcome.status == HOST_TURN_OK
        assert len(mod.gate_turns) == gate_calls, "宿主回合不得再次经过普通睡眠闸门"
        request = generate.call_args.args[0]
        assert request.brief == BRIEF and request.pending_ids == ()
        commit.assert_called_once()
        assert commit.call_args.args[3] == 0, "主动开口不得宣称覆盖任何积压"
        assert commit.call_args.args[4] == (), "主动开口不得携带 pending_ids"
        assert tuple(coordinator._pending) == pending
        assert core.store.get_state(PENDING_INBOX_KEY) == str(pending[0])
        assert core.client.calls == 1
        assert session.replies == [PROACTIVE_REPLY]
        assert session.users == ["睡眠期间留言一", "睡眠期间留言二"]
        assert session.errors == []
        ingest.assert_not_called()
        assert _rows(core) == [
            ("user", "睡眠期间留言一", ()),
            ("user", "睡眠期间留言二", ()),
            ("assistant", PROACTIVE_REPLY, ()),
        ]
        header, _, dynamic = core.client.call_log[0]
        assert header == core.context_builder.system_instruction
        assert escape(BRIEF) in dynamic and "catchup_timeline" not in dynamic


def test_multithreaded_handle_requests_preserve_enqueue_order_without_loss(
    tmp_path, local_mods, monkeypatch,
):
    count = 6
    replies = tuple(f"主动回复{index}" for index in range(count + 1))
    with _session(
        tmp_path, local_mods, replies, client_type=BlockingClient,
    ) as session:
        core, coordinator, mod = session.core, session.coordinator, session.mod
        briefs = [f"并发简报{index}" for index in range(count + 1)]
        submitted = []
        order_lock = threading.Lock()
        original_enqueue = coordinator._enqueue_host

        def observe_enqueue(brief, scene, dispatch):
            # 原方法在协调器锁内入队；外层记录锁保证记录顺序就是实际入队顺序。
            with order_lock:
                future = original_enqueue(brief, scene, dispatch)
                submitted.append(brief)
                return future

        monkeypatch.setattr(coordinator, "_enqueue_host", observe_enqueue)
        ingest = Mock(wraps=core.ingest_user)
        monkeypatch.setattr(core, "ingest_user", ingest)

        first = mod.handle.request_proactive(briefs[0])
        assert core.client.started.wait(WAIT), "首个宿主回合未开始"
        start = threading.Barrier(count + 1)
        futures = [None] * (count + 1)
        futures[0] = first

        def request(index):
            start.wait(timeout=WAIT)
            futures[index] = mod.handle.request_proactive(briefs[index])

        threads = [
            threading.Thread(target=request, args=(index,), daemon=True)
            for index in range(1, count + 1)
        ]
        for thread in threads:
            thread.start()
        start.wait(timeout=WAIT)
        for thread in threads:
            thread.join(WAIT)
            assert not thread.is_alive(), "句柄入队不应等待前一轮生成完成"
        assert all(future is not None for future in futures)
        assert submitted[0] == briefs[0]
        core.client.release.set()

        outcomes = [future.result(timeout=WAIT) for future in futures]
        assert [outcome.status for outcome in outcomes] == [HOST_TURN_OK] * (count + 1)
        _wait_for(coordinator.barrier)
        ingest.assert_not_called()
        assert session.users == [] and session.errors == []
        assert core.client.calls == count + 1
        assert len(submitted) == len(set(submitted)) == count + 1
        # 不假设线程抢占顺序；以真实入队顺序核对提示词顺序。
        prompted = []
        for header, _, dynamic in core.client.call_log:
            assert header == core.context_builder.system_instruction
            matches = [brief for brief in briefs if escape(brief) in dynamic]
            assert len(matches) == 1
            prompted.append(matches[0])
        assert prompted == submitted
        # FakeClient 按调用序号返回回复，与 brief 无关；因此只钉住不变量：
        # 入队顺序 = 提示词顺序 = 落盘顺序 = 分发顺序，不丢不乱序。
        assert session.replies == list(replies[: count + 1])
        assert _rows(core) == [("assistant", reply, ()) for reply in session.replies]
        assert [row.msg_id for row in core.raw_log.read_all()] == list(range(1, count + 2))


@pytest.mark.parametrize("failure", ["mod", "model", "dispatch"])
def test_handle_failure_is_sanitized_once_and_main_chain_survives(
    failure, tmp_path, local_mods, monkeypatch, caplog,
):
    secret = "sk-" + "private" * 5
    private_message = "private exception " + secret + " " + str(tmp_path)
    replies = (PROACTIVE_REPLY, ORDINARY_REPLY) if failure == "dispatch" else (ORDINARY_REPLY,)
    with _session(tmp_path, local_mods, replies) as session:
        core, coordinator, host, mod = (
            session.core, session.coordinator, session.host, session.mod,
        )
        ingest = Mock(wraps=core.ingest_user)
        monkeypatch.setattr(core, "ingest_user", ingest)
        caplog.clear()

        original_chat = core.client.chat
        if failure == "mod":
            # 从 Mod 可见请求边界注入异常；句柄必须把它转换为 failed 回执。
            host.bind_host_turn_requester(Mock(side_effect=RuntimeError(private_message)))
        elif failure == "model":
            monkeypatch.setattr(core.client, "chat", Mock(side_effect=LLMError(private_message)))
        else:
            monkeypatch.setattr(
                coordinator, "_on_reply", Mock(side_effect=RuntimeError(private_message)),
            )

        outcome = mod.handle.request_proactive(BRIEF).result(timeout=WAIT)

        assert outcome == HostTurnOutcome(HOST_TURN_FAILED)
        assert outcome.status == HOST_TURN_FAILED
        records = [record for record in caplog.records if record.levelno >= logging.WARNING]
        assert len(records) == 1
        assert records[0].name.startswith("app.")
        assert records[0].exc_info is None
        for marker in (secret, BRIEF, private_message, "private exception", str(tmp_path)):
            assert marker not in caplog.text
        assert secret not in (
            core.raw_log.path.read_text(encoding="utf-8")
            if core.raw_log.path.exists() else ""
        )
        ingest.assert_not_called()
        assert session.errors == []
        expected_head = [("assistant", PROACTIVE_REPLY, ())] if failure == "dispatch" else []
        assert _rows(core) == expected_head

        # 故障只影响本次请求；恢复故障点后，下一轮普通用户对话真实走通。
        if failure == "mod":
            host.bind_host_turn_requester(coordinator.request_host_turn)
        elif failure == "model":
            monkeypatch.setattr(core.client, "chat", original_chat)
        else:
            monkeypatch.setattr(coordinator, "_on_reply", session.replies.append)
        coordinator.submit("普通输入")
        _wait_for(coordinator.barrier)

        ingest.assert_called_once_with("普通输入", None)
        assert session.users == ["普通输入"]
        assert session.replies == [ORDINARY_REPLY]
        assert session.errors == []
        assert _rows(core) == expected_head + [
            ("user", "普通输入", ()), ("assistant", ORDINARY_REPLY, ()),
        ]
        assert len([
            record for record in caplog.records if record.levelno >= logging.WARNING
        ]) == 1


@pytest.mark.parametrize("state", ["disabled", "no-mod", "no-requester", "no-backlog"])
def test_closed_handle_rejects_with_byte_identical_state_zero_io_and_zero_logs(
    state, tmp_path, local_mods, monkeypatch, caplog,
):
    with _session(tmp_path, local_mods, (ORDINARY_REPLY,)) as session:
        core, host, mod = session.core, session.host, session.mod
        core.raw_log.append("user", "既有问题")
        core.raw_log.append("assistant", "既有回答")

        if state == "disabled":
            monkeypatch.setattr(
                host, "_config",
                replace(host._config, mod_host=replace(host._config.mod_host, enabled=False)),
            )
        elif state == "no-mod":
            # 先由真实生产绑定取得句柄，再经真实重载进入无 Mod 代际。
            (tmp_path / "config" / "mods" / "probe.yaml").unlink()
            host.set_capabilities(frozenset({"empty-generation"}))
            assert host.mods() == {}
        elif state == "no-requester":
            host.bind_host_turn_requester(None)

        before = core.raw_log.path.read_bytes()
        observations = (list(session.users), list(session.replies), list(session.errors))
        probes = []
        for obj, name in (
            (core.raw_log, "append"),
            (core.raw_log, "read_all"),
            (core.raw_log, "max_msg_id"),
            (core.store, "get_state"),
            (core.store, "set_state"),
            (core.retriever, "search"),
            (core.client, "chat"),
        ):
            probe = Mock(wraps=getattr(obj, name))
            monkeypatch.setattr(obj, name, probe)
            probes.append(probe)
        caplog.clear()
        caplog.set_level(logging.DEBUG)

        future = (
            mod.handle.request_catchup()
            if state == "no-backlog" else mod.handle.request_proactive(BRIEF)
        )
        outcome = future.result(timeout=WAIT)

        assert future.done() and future.exception() is None
        assert outcome == HostTurnOutcome(HOST_TURN_REJECTED)
        assert outcome.status == HOST_TURN_REJECTED
        assert core.raw_log.path.read_bytes() == before
        assert (session.users, session.replies, session.errors) == (
            observations[0], observations[1], observations[2],
        )
        assert core.client.calls == 0 and core.client.call_log == []
        for probe in probes:
            probe.assert_not_called()
        assert caplog.records == []
