"""离线贯通真实 ModHost、C6c 回调、C3 挂起和主对话动态注入。"""

import json
from contextlib import closing
from dataclasses import replace
from threading import Event
from unittest.mock import Mock

import pytest

from app import net_explore as net
from app.mod_host import PENDING_INBOX_KEY
from app.session import DELEGATE_READ_PLACEHOLDER, DELEGATE_READ_UNTRUSTED_NOTE, TurnCoordinator
from tests.test_c3_delegate_read import _rows, build  # noqa: F401
from tests.test_c6c_url_host import env  # noqa: F401


URL = "https://example.org/article?q=" + "a" * 210
TEXT = f"请读一下（{URL}）。"


def _session(core, host, *, timeout=5):
    core.mod_host = host
    return closing(TurnCoordinator(
        core, host=host, gate=host.gate_decision, inject=host.collect_dynamic_blocks,
        base_window=0.05, delegate_timeout=timeout,
    ))


@pytest.mark.parametrize("outcome", ["body", "empty", "timeout"])
def test_url_delegate_through_worker_and_chat(build, env, monkeypatch, outcome):
    core = build(media_enabled=False)
    core.config = replace(core.config, mod_host=replace(core.config.mod_host, url_body_enabled=True))
    mod = env.declare()
    mod.delegate_url_read_request = Mock(return_value=(URL,))
    mod.dynamic_blocks = lambda turn: ("原有动态材料",)
    body = "  " if outcome == "empty" else "正文 <节选>"
    env.url_client.return_value.chat.return_value = json.dumps([dict(url=URL, body=body, summary="不要注入摘要")])
    suspended = Event()
    save = core.store.set_state

    def record(key, value):
        save(key, value)
        if key == PENDING_INBOX_KEY and value == "1":
            suspended.set()

    monkeypatch.setattr(core.store, "set_state", record)
    with closing(env.host(url_body_enabled=True)) as host, _session(
        core, host, timeout=0.1 if outcome == "timeout" else 5,
    ) as coordinator:
        coordinator.submit(TEXT)
        coordinator.flush()
        assert suspended.wait(5)
        env.queue.submit.assert_called_once()
        turn = mod.delegate_url_read_request.call_args.args[0]
        assert (turn.msg_ids, turn.text) == ((1,), TEXT)
        assert env.client.call_count == 0
        assert env.url_client.call_args.kwargs["timeout_seconds"] == 60
        users = [("user", TEXT)]
        if outcome != "timeout":
            assert _rows(core) == users
            coordinator.submit("只讲重点")
            users.append(("user", "只讲重点"))
            assert _rows(core) == users and core.client.calls == 0
            env.queue.run_next()
        coordinator.barrier()
        if outcome == "timeout":
            env.url_client.return_value.chat.assert_not_called()
            env.queue.run_next()  # 迟到的正文不能补发一轮。
            coordinator.barrier()

    request = env.url_client.return_value.chat.call_args.kwargs
    assert request["system_instruction"] == net.URL_BODY_SYSTEM_INSTRUCTION
    assert URL in request["user_text"]
    assert _rows(core) == users + [("assistant", "ok")]
    assert core.store.get_state(PENDING_INBOX_KEY) == "0"
    assert core.client.calls == 1
    system, history, prompt = core.client.call_log[0]
    assert "正文" not in system and all("正文" not in row["text"] for row in history)
    assert "原有动态材料" in prompt and "不要注入摘要" not in prompt
    if outcome != "timeout":
        assert "只讲重点" in prompt
    if outcome == "body":
        assert DELEGATE_READ_UNTRUSTED_NOTE in prompt and "正文 &lt;节选&gt;" in prompt
        assert DELEGATE_READ_PLACEHOLDER not in prompt
    else:
        assert DELEGATE_READ_PLACEHOLDER + "（链接 1）" in prompt
        assert "节选" not in prompt and "我看了" not in prompt


def test_default_off_preserves_turn_and_search(build, env):
    baseline = build("baseline", media_enabled=False)
    with closing(TurnCoordinator(baseline, base_window=0.05)) as coordinator:
        coordinator.submit(TEXT)
        coordinator.barrier()

    core = build(media_enabled=False)
    handles = []
    mod = env.declare()
    mod.bind_net_explorer = handles.append
    mod.delegate_url_read_request = Mock(return_value=(URL,))
    with closing(env.host()) as host:
        with _session(core, host) as coordinator:
            coordinator.submit(TEXT)
            coordinator.barrier()
        mod.delegate_url_read_request.assert_not_called()
        env.queue.submit.assert_not_called()
        assert core.client.call_log == baseline.client.call_log
        assert core.raw_log.path.read_bytes() == baseline.raw_log.path.read_bytes()
        explore, = handles
        assert explore(URL, mode="url_body") is None
        assert explore("查" * 201) is None
        item = dict(title="标题", summary="摘要", url="https://example.org/", relevance="高")
        env.client.return_value.chat.return_value = json.dumps([dict(item, body="正文")] * 6)
        result = explore("查" * 200)
        env.queue.run_next()
        assert result.result(timeout=0) == [item] * 5
        assert env.client.call_args.kwargs["json_schema"] == net.NET_EXPLORE_SCHEMA
        assert env.client.return_value.chat.call_args.kwargs["system_instruction"] == net.NET_EXPLORE_SYSTEM_INSTRUCTION
