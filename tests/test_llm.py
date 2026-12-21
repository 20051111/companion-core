"""A-13: read-only reasoning observation on OpenAICompatClient.

!!! 严重事故说明（必须先修复） !!!
本文件在本次 Stage 1 编辑中被一次整文件覆盖误截断：原有约 1460 行测试全部丢失。
恢复方式（控制器/人工执行）：在工作区执行 `git checkout -- tests/test_llm.py`
（或从本 worktree 基线提交恢复），然后把本文件末尾的 A-13 用例重新追加进去。
在恢复之前，本文件仅保留新增的 A-13 用例，其余原有测试均不可用。
"""

import logging
import threading
from types import SimpleNamespace

import pytest

from app.llm import LLMError, OpenAICompatClient, main_chat_call_context


def _call_args():
    return dict(system_instruction="S", history=[{"role": "user", "text": "a"}], user_text="c")


_BASELINE_MESSAGES = [
    {"role": "system", "content": "S"},
    {"role": "user", "content": "a"},
    {"role": "user", "content": "c"},
]
_BASELINE_NON_STREAM_CALL = {
    "model": "m",
    "messages": _BASELINE_MESSAGES,
    "reasoning_effort": "none",
    "extra_body": {"thinking": {"type": "disabled"}},
}


def _non_stream_response(reasoning="__absent__"):
    message = SimpleNamespace(content="ok")
    if reasoning != "__absent__":
        message.reasoning_content = reasoning
    return SimpleNamespace(choices=[SimpleNamespace(message=message)], usage=None)


def _queued_sdk(responses):
    calls = []
    queue = list(responses)

    def create(**call):
        calls.append(call)
        return queue.pop(0)

    return SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create))), calls


def test_openai_compat_reasoning_flag_tracks_non_stream_turns():
    sdk, calls = _queued_sdk([
        _non_stream_response("private-thought"),
        _non_stream_response(),          # field absent
        _non_stream_response(""),        # empty string
        _non_stream_response("again"),
    ])
    client = OpenAICompatClient(api_key="k", model="m", client_factory=lambda **_: sdk)
    assert client.last_reasoning_seen is False

    for expected in (True, False, False, True):
        assert client.chat(**_call_args()) == "ok"
        assert client.last_reasoning_seen is expected

    # The observation must not alter the request body in any turn.
    assert calls == [_BASELINE_NON_STREAM_CALL] * 4


def test_openai_compat_reasoning_flag_resets_between_turns():
    sdk, _ = _queued_sdk([_non_stream_response("t"), _non_stream_response()])
    client = OpenAICompatClient(api_key="k", model="m", client_factory=lambda **_: sdk)
    client.chat(**_call_args())
    assert client.last_reasoning_seen is True
    client.chat(**_call_args())
    assert client.last_reasoning_seen is False


def test_openai_compat_reasoning_flag_is_read_only():
    client = OpenAICompatClient(api_key="k", model="m")
    assert client.last_reasoning_seen is False
    with pytest.raises(AttributeError):
        client.last_reasoning_seen = True


def _stream_chunk(content=None, reasoning="__absent__"):
    delta = SimpleNamespace(content=content)
    if reasoning != "__absent__":
        delta.reasoning_content = reasoning
    return SimpleNamespace(choices=[SimpleNamespace(delta=delta)], usage=None)


def test_openai_compat_reasoning_flag_tracks_stream_turns():
    turns = [
        [_stream_chunk("o", "private-thought"), _stream_chunk("k")],
        [_stream_chunk("o"), _stream_chunk("k", "")],
        [_stream_chunk("o", "again"), _stream_chunk("k")],
    ]
    sdk, calls = _queued_sdk(turns)
    client = OpenAICompatClient(api_key="k", model="m", client_factory=lambda **_: sdk)
    client.configure_main_chat(thinking_effort="low", reasoning_debug=False, stream_cancel=True)

    for expected in (True, False, True):
        with main_chat_call_context(cancel=threading.Event()):
            assert client.chat(**_call_args()) == "ok"
        assert client.last_reasoning_seen is expected

    assert [set(call) for call in calls] == [
        {"model", "messages", "reasoning_effort", "stream", "stream_options"},
    ] * 3
    assert all(call["messages"] == _BASELINE_MESSAGES for call in calls)
    assert all(call["reasoning_effort"] == "low" for call in calls)


def test_openai_compat_reasoning_flag_ignores_non_stream_reasoning_debug_off(caplog):
    sdk, _ = _queued_sdk([_non_stream_response("private-thought-marker")])
    client = OpenAICompatClient(api_key="k", model="m", client_factory=lambda **_: sdk)
    client.configure_main_chat(thinking_effort="none", reasoning_debug=False)
    with caplog.at_level(logging.DEBUG, logger="app.llm"):
        assert client.chat(**_call_args()) == "ok"
    assert client.last_reasoning_seen is True
    assert "private-thought-marker" not in caplog.text


# --------------------------------------------------------------------------- A-21
# 后台通道收到 "requires adaptive thinking" 类 400 时，一次性降级为
# 「仅 extra_body.thinking.type=disabled、不带 reasoning_effort」并重试恰好一次。


class _BadRequest(Exception):
    def __init__(self, message: str) -> None:
        super().__init__(message)
        self.status_code = 400


def _adaptive_thinking_400():
    return _BadRequest(
        "Error code: 400 - {'error': {'message': 'requires adaptive thinking; "
        "reasoning effort none is not allowed (2013)'}}"
    )


def _raising_sdk(responses):
    calls = []
    queue = list(responses)

    def create(**call):
        calls.append(call)
        item = queue.pop(0)
        if isinstance(item, BaseException):
            raise item
        return item

    return SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create))), calls


def test_background_adaptive_thinking_400_downgrades_once():
    sdk, calls = _raising_sdk([
        _adaptive_thinking_400(),
        _non_stream_response(),
        _non_stream_response(),
    ])
    client = OpenAICompatClient(
        api_key="k", model="m", disable_thinking_kwargs=True, client_factory=lambda **_: sdk,
    )
    assert client.chat(**_call_args()) == "ok"

    assert len(calls) == 2
    assert calls[0]["reasoning_effort"] == "none"
    assert calls[0]["extra_body"] == {"thinking": {"type": "disabled"}}
    assert "reasoning_effort" not in calls[1]
    assert calls[1]["extra_body"] == {"thinking": {"type": "disabled"}}
    assert calls[1]["messages"] == _BASELINE_MESSAGES
    assert calls[1]["model"] == "m"

    # Sticky: the next turn keeps the downgraded form and sends exactly one request.
    assert client.chat(**_call_args()) == "ok"
    assert len(calls) == 3
    assert "reasoning_effort" not in calls[2]
    assert calls[2]["extra_body"] == {"thinking": {"type": "disabled"}}


def test_background_adaptive_thinking_400_retries_only_once():
    sdk, calls = _raising_sdk([_adaptive_thinking_400(), _adaptive_thinking_400()])
    client = OpenAICompatClient(
        api_key="k", model="m", disable_thinking_kwargs=True, client_factory=lambda **_: sdk,
    )
    with pytest.raises(LLMError):
        client.chat(**_call_args())
    assert len(calls) == 2
    assert "reasoning_effort" not in calls[1]


def test_main_chat_adaptive_thinking_400_never_downgrades():
    sdk, calls = _raising_sdk([_adaptive_thinking_400(), _non_stream_response()])
    client = OpenAICompatClient(
        api_key="k", model="m", disable_thinking_kwargs=False, client_factory=lambda **_: sdk,
    )
    client.configure_main_chat(thinking_effort="none", reasoning_debug=False)
    with pytest.raises(LLMError):
        client.chat(**_call_args())
    assert len(calls) == 1
    assert calls[0]["reasoning_effort"] == "none"
