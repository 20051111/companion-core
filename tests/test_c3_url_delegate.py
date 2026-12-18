"""URL 代读与媒体共用 C3 当轮挂起；复用 tmp_path 下的真实日志、Store 和假模型。"""

import threading
from concurrent.futures import Future
from contextlib import closing
from dataclasses import replace
from unittest.mock import patch

import pytest

from app.mod_host import PENDING_INBOX_KEY
from app.session import (
    DELEGATE_READ_PLACEHOLDER, DELEGATE_READ_UNTRUSTED_NOTE, TurnCoordinator, resolve_delegate_read,
)
from tests.test_c3_delegate_read import REF, _FakeMediaService, _rows, build  # noqa: F401

URL = "https://example.org/articles/42?lang=zh&view=full#topic"
TEXT = f"帮我看看（{URL}）。"


class _Host:
    def __init__(self, *, available=True):
        self.available = available
        self.future = Future()
        self.requests = []

    def has_url_delegate(self):
        return self.available

    def delegate_url_read_request(self, turn):
        self.requests.append(turn)
        return ((URL, self.future),)

    def delegate_read_request(self, turn):
        return (REF,)

    def collect_outbound(self):
        return ()


def _session(core, host, *, enabled=True, timeout=2, gate=lambda turn: True, **kwargs):
    core.config = replace(core.config, mod_host=replace(core.config.mod_host, url_body_enabled=enabled))
    return closing(TurnCoordinator(
        core, base_window=0.05, host=host, gate=gate,
        inject=lambda turn: ("原有动态材料",), delegate_timeout=timeout, **kwargs,
    ))


@pytest.mark.parametrize("media_enabled", [False, True])
def test_url_wait_protects_logged_batch_and_merges_followup(build, monkeypatch, media_enabled):
    core = build(media_enabled=media_enabled)
    core.config = replace(core.config, media=replace(core.config.media, inbound_enabled=False))
    host = _Host()
    core.mod_host = host
    assert resolve_delegate_read(core) is None
    protected = threading.Event()
    save = core.store.set_state

    def record(key, value):
        save(key, value)
        if key == PENDING_INBOX_KEY and value == "1":
            protected.set()

    monkeypatch.setattr(core.store, "set_state", record)
    with _session(core, host) as coordinator:
        coordinator.submit(TEXT)
        coordinator.flush()
        assert protected.wait(5)
        assert coordinator._state == "SUSPENDED"
        assert _rows(core) == [("user", TEXT)]
        coordinator.submit("只讲重点")
        assert _rows(core) == [("user", TEXT), ("user", "只讲重点")]
        assert core.store.get_state(PENDING_INBOX_KEY) == "1"
        assert core.client.calls == 0
        host.future.set_result([{"url": URL, "body": "正文 <第一段>"}])
        coordinator.barrier()

    assert [(t.msg_ids, t.text) for t in host.requests] == [((1,), TEXT)]
    assert _rows(core) == [("user", TEXT), ("user", "只讲重点"), ("assistant", "ok")]
    assert core.store.get_state(PENDING_INBOX_KEY) == "0"
    assert core.client.calls == 1
    system, history, prompt = core.client.call_log[0]
    assert "正文" not in system and all("正文" not in row["text"] for row in history)
    assert "原有动态材料" in prompt and "只讲重点" in prompt
    assert DELEGATE_READ_UNTRUSTED_NOTE in prompt and "正文 &lt;第一段&gt;" in prompt
    assert DELEGATE_READ_PLACEHOLDER not in prompt


def test_url_result_does_not_bypass_gate_or_follow_denied_text_into_next_turn(build):
    core = build(media_enabled=False)
    host = _Host()
    host.future.set_result([{"url": URL, "body": "本轮专属正文"}])
    with _session(core, host, gate=lambda turn: turn.text == "继续") as coordinator:
        coordinator.submit(TEXT)
        coordinator.barrier()
        assert core.client.calls == 0
        assert _rows(core) == [("user", TEXT)]
        assert core.store.get_state(PENDING_INBOX_KEY) == "1"
        coordinator.submit("继续")
        coordinator.barrier()
    assert len(host.requests) == 1 and core.client.calls == 1
    assert "本轮专属正文" not in core.client.call_log[0][2]
    assert core.store.get_state(PENDING_INBOX_KEY) == "0"


@pytest.mark.parametrize("failure", ["timeout", "rejected", "exception", "empty", "blank"])
def test_failed_url_read_only_adds_a_current_turn_placeholder(build, failure):
    core = build(media_enabled=False, replies=("ok", "下一轮"))
    host = _Host()
    if failure == "rejected":
        host.future = None
    elif failure == "exception":
        host.future.set_exception(RuntimeError("读取失败"))
    elif failure == "empty":
        host.future.set_result([])
    elif failure == "blank":
        host.future.set_result([{"url": URL, "body": "  "}])
    with _session(core, host, timeout=0.1) as coordinator:
        coordinator.submit(TEXT)
        coordinator.barrier()
        assert _rows(core) == [("user", TEXT), ("assistant", "ok")]
        system, _, prompt = core.client.call_log[0]
        assert DELEGATE_READ_PLACEHOLDER in prompt and DELEGATE_READ_PLACEHOLDER not in system
        assert "我看了" not in prompt and "已读完" not in prompt
        if failure == "timeout":
            host.future.set_result([{"url": URL, "body": "迟到正文"}])
        coordinator.submit("换个话题")
        coordinator.barrier()
    assert len(host.requests) == 1 and core.client.calls == 2
    assert "迟到正文" not in core.client.call_log[1][2]
    assert DELEGATE_READ_PLACEHOLDER not in core.client.call_log[1][2]


def test_media_and_url_share_one_suspension_and_keep_separate_scope(build):
    core = build(media_enabled=True)
    host = _Host()
    host.media_service = _FakeMediaService(describe=lambda ref: "图片描述")
    host.future.set_result([{"url": URL, "body": "网页内容"}])
    with _session(core, host, delegate_read=lambda turn: (URL, "media/other.png", REF)) as coordinator:
        with patch.object(coordinator, "_delegate_suspend", wraps=coordinator._delegate_suspend) as suspend:
            coordinator.submit(TEXT, media=[REF])
            coordinator.barrier()
            assert suspend.call_count == 1
    assert host.media_service.calls == [REF]
    assert len(host.requests) == 1 and core.client.calls == 1
    prompt = core.client.call_log[0][2]
    assert "图片描述" in prompt and "网页内容" in prompt


@pytest.mark.parametrize("case", ["disabled", "no_hook", "no_url"])
def test_closed_url_path_is_identical_to_unwired_turn(build, case):
    text = "没有链接" if case == "no_url" else TEXT
    baseline = build("unwired", media_enabled=False)
    with _session(baseline, None, enabled=False) as coordinator:
        coordinator.submit(text)
        coordinator.barrier()
    core = build("closed", media_enabled=False)
    host = _Host(available=case != "no_hook")
    with _session(core, host, enabled=case != "disabled") as coordinator:
        with patch.object(coordinator, "_delegate_suspend", wraps=coordinator._delegate_suspend) as suspend:
            coordinator.submit(text)
            coordinator.barrier()
            suspend.assert_not_called()
    assert not host.requests
    assert core.store.get_state(PENDING_INBOX_KEY) is None
    assert core.raw_log.path.read_bytes() == baseline.raw_log.path.read_bytes()
    assert core.client.call_log == baseline.client.call_log


def test_url_must_be_a_complete_link_in_this_batch_not_a_prefix_or_history(build):
    core = build(media_enabled=False)
    core.raw_log.append("user", URL)
    core.raw_log.append("assistant", "之前的答复")
    host = _Host()
    host.future.set_result([{"url": URL, "body": "不应注入"}])
    with _session(core, host) as coordinator:
        coordinator.submit(URL + "-other")
        coordinator.barrier()
    assert core.store.get_state(PENDING_INBOX_KEY) is None
    prompt = core.client.call_log[0][2]
    assert "不应注入" not in prompt and DELEGATE_READ_PLACEHOLDER not in prompt
