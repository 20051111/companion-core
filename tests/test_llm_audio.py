"""C2b Stage 1 · 音频元素在 chat_rich 两侧落地（离线、零网络、零真实 SDK 调用）。

仅覆盖 ``app/llm.py``：``_validate_media`` 放宽接受 ``kind == "audio"``，Gemini 走
``gt.Part.from_bytes``（与图片同构），OpenAI 兼容走 ``input_audio``（base64 只存在于请求体内存）。
"""

import base64
import inspect
import logging
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from app.llm import FakeClient, GeminiClient, LLMError, OpenAICompatClient, _validate_media

WAV_BYTES = b"RIFF$\x00\x00\x00WAVEfmt \x10\x00\x00\x00"
MP3_BYTES = b"ID3\x04\x00\x00\x00\x00\x00\x00fake-mp3"
AAC_BYTES = b"\xff\xf1\x50\x80fake-aac"


def _audio(data=WAV_BYTES, mime="audio/wav"):
    return {"kind": "audio", "data": data, "mime": mime}


def _image(data=b"\x89PNGfake", mime="image/png"):
    return {"kind": "image", "data": data, "mime": mime}


def _call_args():
    return dict(system_instruction="S", history=[{"role": "user", "text": "a"}], user_text="c")


def _b64(data):
    return base64.b64encode(bytes(data)).decode("ascii")


class _GeminiSDK:
    """Records the request; never touches the network."""

    def __init__(self, outcomes=("ok",)):
        self._outcomes = iter(outcomes)
        self.requests = []
        self.models = SimpleNamespace(generate_content=self._generate)

    def _generate(self, **request):
        self.requests.append(request)
        outcome = next(self._outcomes)
        if isinstance(outcome, Exception):
            raise outcome
        return SimpleNamespace(text=outcome)


class _OpenAISDK:
    def __init__(self, *, content="ok", error=None):
        self.requests = []
        self.error = error
        self.chat = SimpleNamespace(completions=SimpleNamespace(create=self._create))
        self._content = content

    def _create(self, **request):
        self.requests.append(request)
        if self.error is not None:
            raise self.error
        return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=self._content))])


def _gemini(sdk, **options):
    return GeminiClient(api_key="test-key-audio", model="test-model-main", client_factory=lambda **_: sdk, **options)


def _openai(sdk, **options):
    return OpenAICompatClient(api_key="test-key-audio", model="test-model-main", client_factory=lambda **_: sdk, **options)


# ---------------------------------------------------------------- _validate_media


def test_validate_media_accepts_audio_and_returns_tuple():
    items = (_audio(), _image())
    result = _validate_media(items)
    assert isinstance(result, tuple)
    assert result == items
    assert result[0]["kind"] == "audio" and result[0]["mime"] == "audio/wav"


def test_validate_media_normalizes_buffers_for_audio():
    raw = [{"kind": "audio", "data": bytearray(WAV_BYTES), "mime": "audio/wav"},
           {"kind": "audio", "data": memoryview(MP3_BYTES), "mime": "audio/mpeg"}]
    result = _validate_media(raw)
    assert isinstance(result, tuple) and len(result) == 2
    assert all(isinstance(item["data"], bytes) for item in result)
    assert result[0]["data"] == WAV_BYTES and result[1]["data"] == MP3_BYTES
    assert isinstance(raw[0]["data"], bytearray) and isinstance(raw[1]["data"], memoryview)


@pytest.mark.parametrize("mime", ["audio/wav", "audio/mpeg", "audio/aac", "audio/ogg", "audio/flac", "audio/aiff"])
def test_validate_media_accepts_every_direct_read_audio_mime(mime):
    assert _validate_media((_audio(mime=mime),))[0]["mime"] == mime


@pytest.mark.parametrize("item", [
    pytest.param({"kind": "video", "data": b"x", "mime": "video/mp4"}, id="unknown-kind"),
    pytest.param({"kind": "document", "data": b"x", "mime": "application/pdf"}, id="unknown-kind-2"),
    pytest.param(_audio(mime="image/png"), id="audio-with-image-mime"),
    pytest.param(_audio(mime="text/plain"), id="audio-with-text-mime"),
    pytest.param(_audio(mime=""), id="empty-mime"),
    pytest.param(_audio(mime=None), id="non-string-mime"),
    pytest.param(_audio(mime=b"audio/wav"), id="bytes-mime"),
    pytest.param(_audio(data="not-bytes"), id="non-bytes-data"),
    pytest.param(_audio(data=123), id="int-data"),
    pytest.param({"kind": "audio", "data": WAV_BYTES}, id="no-mime"),
    pytest.param({"kind": "audio", "mime": "audio/wav"}, id="no-data"),
    pytest.param({"data": WAV_BYTES, "mime": "audio/wav"}, id="no-kind"),
    pytest.param({"kind": 1, "data": WAV_BYTES, "mime": "audio/wav"}, id="non-string-kind"),
    pytest.param("audio", id="not-a-dict"),
])
def test_validate_media_rejects_bad_audio_items(item):
    with pytest.raises(LLMError):
        _validate_media((item,))


def test_validate_media_still_rejects_non_sequence_and_image_mime():
    with pytest.raises(LLMError, match="^media must be a sequence of dictionaries$"):
        _validate_media(None)
    with pytest.raises(LLMError, match="image MIME type"):
        _validate_media((_image(mime="text/plain"),))


# ---------------------------------------------------------------- Gemini side


def test_gemini_audio_is_sent_as_original_bytes_with_original_mime():
    sdk = _GeminiSDK()
    client = _gemini(sdk)
    assert client.chat_rich(**_call_args(), media=(_audio(),)) == "ok"
    [request] = sdk.requests
    text_part, audio_part = request["contents"][-1].parts
    assert text_part.text == "c"
    assert audio_part.text in (None, "")
    assert audio_part.inline_data.data == WAV_BYTES
    assert audio_part.inline_data.mime_type == "audio/wav"
    assert request["config"].system_instruction == "S"
    assert request["config"].thinking_config.thinking_budget == 0
    assert request["config"].thinking_config.include_thoughts is False


def test_gemini_audio_and_image_share_one_from_bytes_shape():
    from google.genai import types as gt

    sdk = _GeminiSDK()
    client = _gemini(sdk)
    media = (_image(), _audio(mime="audio/mpeg", data=MP3_BYTES))
    assert client.chat_rich(**_call_args(), media=media) == "ok"
    parts = sdk.requests[0]["contents"][-1].parts
    assert [part.inline_data.mime_type for part in parts[1:]] == ["image/png", "audio/mpeg"]
    assert [part.inline_data.data for part in parts[1:]] == [b"\x89PNGfake", MP3_BYTES]
    for content in sdk.requests[0]["contents"]:
        assert gt.Content.model_validate(content.model_dump(exclude_none=True)) == content


def test_gemini_audio_retries_and_keeps_media_on_every_attempt():
    sdk = _GeminiSDK((RuntimeError("503: overloaded"), RuntimeError("UNAVAILABLE: overloaded"), "recovered"))
    sleeps, jitters = [], []
    client = _gemini(sdk, sleep=sleeps.append, random_uniform=lambda low, high: jitters.append((low, high)) or 0.25)
    assert client.chat_rich(**_call_args(), media=(_audio(),)) == "recovered"
    assert len(sdk.requests) == 3
    assert sleeps == [1.25, 2.25]
    for request in sdk.requests:
        _text, audio_part = request["contents"][-1].parts
        assert audio_part.inline_data.data == WAV_BYTES


def test_gemini_audio_failure_wraps_llmerror_and_empty_response_still_raises():
    error = RuntimeError("boom")
    sdk = _GeminiSDK((error,))
    with pytest.raises(LLMError, match="^gemini call failed: boom$") as caught:
        _gemini(sdk).chat_rich(**_call_args(), media=(_audio(),))
    assert caught.value.__cause__ is error

    empty = _GeminiSDK((None,))
    with pytest.raises(LLMError, match="^empty response$"):
        _gemini(empty).chat_rich(**_call_args(), media=(_audio(),))


# ---------------------------------------------------------------- OpenAI-compatible side


@pytest.mark.parametrize(("mime", "expected_format"), [
    ("audio/wav", "wav"),
    ("audio/mpeg", "mp3"),
    ("audio/aac", "aac"),
    ("audio/ogg", "ogg"),
    ("audio/flac", "flac"),
    ("audio/aiff", "aiff"),
    ("audio/x-wav", "wav"),
    ("audio/mp3", "mp3"),
])
def test_openai_audio_element_shape_and_format(mime, expected_format):
    data = AAC_BYTES if mime == "audio/aac" else WAV_BYTES
    sdk = _OpenAISDK()
    client = _openai(sdk)
    assert client.chat_rich(**_call_args(), media=(_audio(data=data, mime=mime),)) == "ok"
    [request] = sdk.requests
    assert request["messages"][-1] == {"role": "user", "content": [
        {"type": "text", "text": "c"},
        {"type": "input_audio", "input_audio": {"data": _b64(data), "format": expected_format}},
    ]}


def test_openai_mixed_media_keeps_order_and_image_shape():
    sdk = _OpenAISDK()
    client = _openai(sdk)
    media = (_image(), _audio(mime="audio/mpeg", data=MP3_BYTES), _image(b"\xff\xd8jpeg", "image/jpeg"))
    assert client.chat_rich(**_call_args(), media=media) == "ok"
    content = sdk.requests[0]["messages"][-1]["content"]
    assert [element["type"] for element in content] == ["text", "image_url", "input_audio", "image_url"]
    assert content[1] == {"type": "image_url", "image_url": {"url": "data:image/png;base64," + _b64(b"\x89PNGfake")}}
    assert content[2] == {"type": "input_audio", "input_audio": {"data": _b64(MP3_BYTES), "format": "mp3"}}
    assert content[3] == {"type": "image_url", "image_url": {"url": "data:image/jpeg;base64," + _b64(b"\xff\xd8jpeg")}}


def test_openai_without_media_keeps_plain_string_content():
    sdk = _OpenAISDK()
    client = _openai(sdk)
    assert client.chat_rich(**_call_args(), media=()) == "ok"
    assert sdk.requests[0]["messages"][-1] == {"role": "user", "content": "c"}


def test_openai_audio_base64_never_reaches_logs_or_error_text(caplog):
    encoded = _b64(WAV_BYTES)
    sdk = _OpenAISDK(error=RuntimeError("transport down"))
    client = _openai(sdk)
    with caplog.at_level(logging.DEBUG, logger="app.llm"):
        with pytest.raises(LLMError, match="^openai-compat call failed: transport down$") as caught:
            client.chat_rich(**_call_args(), media=(_audio(),))
    assert encoded not in str(caught.value)
    assert encoded not in caplog.text
    assert all(encoded not in record.getMessage() for record in caplog.records)
    # The base64 exists only inside the request body handed to the SDK.
    assert sdk.requests[0]["messages"][-1]["content"][1]["input_audio"]["data"] == encoded


def test_openai_audio_failure_wraps_llmerror_and_empty_response_still_raises():
    error = RuntimeError("boom")
    with pytest.raises(LLMError, match="^openai-compat call failed: boom$") as caught:
        _openai(_OpenAISDK(error=error)).chat_rich(**_call_args(), media=(_audio(),))
    assert caught.value.__cause__ is error
    with pytest.raises(LLMError, match="^empty response$"):
        _openai(_OpenAISDK(content=None)).chat_rich(**_call_args(), media=(_audio(),))


# ---------------------------------------------------------------- shared contracts


@pytest.mark.parametrize("mime", ["audio/amr", "audio/x-unknown"])
@pytest.mark.parametrize("cls", [GeminiClient, OpenAICompatClient, FakeClient])
def test_unmapped_audio_mime_rejected_before_call(cls, mime):
    if cls is FakeClient:
        client = FakeClient(("ok",))
    else:
        sdk = _GeminiSDK() if cls is GeminiClient else _OpenAISDK()
        factory = Mock(return_value=sdk)
        client = cls(api_key="test-" + cls.__name__, model="test-model-main", client_factory=factory)

    with pytest.raises(LLMError, match="^unsupported audio MIME type$"):
        client.chat_rich(**_call_args(), media=(_audio(mime=mime),))

    if cls is FakeClient:
        assert client.calls == 0
        assert client.call_log == []
        assert client.rich_calls == []
    else:
        factory.assert_not_called()
        assert sdk.requests == []


@pytest.mark.parametrize("cls", [GeminiClient, OpenAICompatClient])
def test_invalid_audio_never_initializes_the_sdk(cls):
    def forbidden_factory(**_kwargs):
        pytest.fail("invalid media must not initialize or call the SDK")

    client = cls(api_key="test-key-audio", model="test-model-main", client_factory=forbidden_factory)
    for bad in (_audio(mime="image/png"), _audio(mime=""), {"kind": "video", "data": b"x", "mime": "video/mp4"},
                _audio(data="not-bytes")):
        with pytest.raises(LLMError):
            client.chat_rich(**_call_args(), media=(bad,))


@pytest.mark.parametrize("cls", [GeminiClient, OpenAICompatClient, FakeClient])
def test_chat_signature_and_behaviour_are_unchanged(cls):
    signature = inspect.signature(cls.chat)
    assert list(signature.parameters) == ["self", "system_instruction", "history", "user_text"]
    assert all(param.kind is inspect.Parameter.KEYWORD_ONLY for param in list(signature.parameters.values())[1:])
    assert signature.return_annotation is str
    assert "media" not in signature.parameters
    assert list(inspect.signature(cls.chat_rich).parameters) == [
        "self", "system_instruction", "history", "user_text", "media",
    ]


def test_fake_client_still_validates_and_records_audio():
    client = FakeClient(("ok",))
    media = (_audio(),)
    assert client.chat_rich(**_call_args(), media=media) == "ok"
    assert client.rich_calls == [("S", ({"role": "user", "text": "a"},), media, "c")]
    with pytest.raises(LLMError):
        client.chat_rich(**_call_args(), media=({"kind": "video", "data": b"x", "mime": "video/mp4"},))
