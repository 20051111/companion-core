"""Offline C2b tests: the OneBot ``record`` (QQ voice) segment of the gateway adapter.

Scope is ``app/adapters/qq_gateway.py`` only: no session audio routing (Stage 2), no LLM
request bodies, no network, no embedding. Everything lives under ``tmp_path``; the downloader
or HTTP response is stubbed, and PyAV is always a controlled stub.

Contract exercised here:
* media enabled and audio declared → a ``record`` segment is downloaded and handed to
  ``MediaLibrary.import_qq_record``; the ref stored in ``media_refs`` is the library's own
  reference, the index entry carries ``source='qq'`` and no URL / rkey / Base64 / data: trace;
* the size is decided by the HTTP response bytes only — a lying ``file_size`` changes nothing;
* SILK (including the QQ ``0x02`` prefix) and unknown magic are archived as unreadable,
  non-billable ``.bin`` refs, yet the main chain still answers;
* a downloader error, a non-bytes payload or a missing/invalid ``url`` degrades the voice
  segment: no ref, exactly one desensitized WARNING, a normal reply, and the shared
  ``AUDIO_UNAVAILABLE_PLACEHOLDER`` reaching the *request* text (never ``raw_logs``);
* a pure voice message that degrades is still submitted — the turn is never swallowed;
* media disabled or audio undeclared → the ``record`` segment is ignored (no download, no file, no ref,
  no log line).
"""

import base64
import hashlib
import io
import json
import logging
import queue
import random
import sys
import threading
import wave
from concurrent.futures import Future
from contextlib import ExitStack, contextmanager
from dataclasses import replace
from datetime import datetime, timezone
from fractions import Fraction
from types import SimpleNamespace

import pytest

from app.adapters.qq_gateway import QQGateway
from app.cli_chat import PURIFY_INSTRUCTION
from app.config import load_config
from app.context_builder import ContextBuilder
from app.core import CompanionCore
from app.embedder import FakeEmbedder
from app.llm import FakeClient
from app.media import AUDIO_UNAVAILABLE_PLACEHOLDER, MediaError, MediaLibrary
from app.memory_pager import MemoryPager
from app.rawlog import RawLog
from app.retrieval import Retriever
from app.store import Store

_CLOCK = 1765121400
_GATEWAY_LOGGER = "app.adapters.qq_gateway"
_FORBIDDEN_TOKENS = ("rkey", "http", "://", "base64", "data:", "SECRET")

_SILK_V3 = b"#!SILK_V3" + bytes(64)
_SILK_PLAIN = b"SILK" + bytes(64)
_SILK_QQ = b"\x02#!SILK_V3" + bytes(64)
_UNKNOWN = b"unknown-container" + bytes(48)


def _clock():
    return _CLOCK


def _background(action):
    result = Future()

    def run():
        try:
            result.set_result(action())
        except BaseException as exc:  # pragma: no cover - surfaced by .result()
            result.set_exception(exc)

    threading.Thread(target=run, daemon=True).start()
    return result


def _wait_for(action):
    return _background(action).result(timeout=5)


def _unexpected(*args, **kwargs):
    pytest.fail("unexpected WebSocket connection or download")


def _wav(frames=4000, rate=8000):
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as handle:
        handle.setparams((1, 2, rate, 0, "NONE", "not compressed"))
        handle.writeframes(bytes(frames))
    return buffer.getvalue()


def _day():
    return datetime.fromtimestamp(_CLOCK, timezone.utc).date().isoformat()


@pytest.fixture
def fake_av(monkeypatch):
    """Controlled PyAV stub: metadata only, never a real demuxer or decoder."""
    stream = SimpleNamespace(duration=2000, time_base=Fraction(1, 8000))

    @contextmanager
    def open_buffer(buffer, *, mode, format, options):
        assert isinstance(buffer, io.BytesIO) and mode == "r"
        assert options["protocol_whitelist"] == "none"
        yield SimpleNamespace(streams=SimpleNamespace(audio=[stream], video=[]), duration=250000)

    monkeypatch.setitem(sys.modules, "av", SimpleNamespace(open=open_buffer, time_base=1000000))
    return SimpleNamespace(stream=stream)


@pytest.fixture
def make_core(tmp_path, example_yaml_path):
    with ExitStack() as stack:
        def build(replies=("ok",), *, admin=(1,), debounce_window=0.05):
            profiles = tmp_path / "profiles"
            profiles.mkdir()
            (profiles / "SOUL.md").write_text("静态角色", encoding="utf-8")
            (profiles / "USER.md").write_text("静态档案", encoding="utf-8")
            cfg = load_config(example_yaml_path, repo_root=tmp_path)
            qq = replace(
                cfg.qq, admin_user_ids=admin, allow_private=True,
                allow_group_ids=(), debounce_window=debounce_window,
            )
            cfg = replace(cfg, qq=qq, paths=replace(cfg.paths, memory_dir=str(profiles)))
            log = RawLog(profiles / "raw_logs.jsonl", clock=_clock)
            store = stack.enter_context(Store(cfg.paths.db_path, categories=cfg.pager.categories, clock=_clock))
            embedder = FakeEmbedder(8)
            retriever = Retriever(store=store, embedder=embedder, retrieval_cfg=cfg.retrieval, clock=_clock)
            builder = ContextBuilder(
                raw_log=log, store=store, retriever=retriever, memory_dir=profiles,
                timezone_name=cfg.timezone, clock=_clock,
            )
            purify = FakeClient(["[]"])
            pager = MemoryPager(
                raw_log=log, store=store, embedder=embedder, client=purify,
                config=cfg, clock=_clock, purify_instruction=PURIFY_INSTRUCTION,
            )
            return CompanionCore(
                config=cfg, raw_log=log, store=store, retriever=retriever, context_builder=builder,
                client=FakeClient(replies), pager=pager, purify_client=purify, clock=_clock,
            )

        yield build


class FakeWS:
    def __init__(self):
        self.sent: list[str] = []
        self.recv_queue = queue.Queue()
        self.closed = False

    def recv(self):
        try:
            return self.recv_queue.get(timeout=5)
        except queue.Empty:
            raise AssertionError("unexpected recv") from None

    def send(self, text):
        self.sent.append(text)

    def close(self):
        self.closed = True

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        self.close()


def _enable_media(core):
    cfg = core.config
    return replace(
        cfg, media=replace(cfg.media, enabled=True, input=("image", "audio")),
        models=replace(cfg.models, main_chat_input=("image", "audio")),
    )


@pytest.fixture
def attach(tmp_path):
    with ExitStack() as stack:
        def build(core, *, downloader=_unexpected, media_library=None):
            ws = FakeWS()
            gateway = QQGateway(
                core, core.config, sleep=lambda _: None, rng=random.Random(1234),
                ws_factory=_unexpected, downloader=downloader, media_library=media_library,
            )
            gateway._ws = ws
            stack.callback(_wait_for, gateway.stop)
            return gateway, ws

        yield build


def _library(tmp_path, **limits):
    return MediaLibrary(tmp_path / "profiles", clock=_clock, **limits)


def _record_event(url, *, text="听语音", **extra):
    data = {"url": url}
    data.update(extra)
    return {
        "post_type": "message", "message_type": "private", "user_id": 1,
        "message": [{"type": "text", "data": {"text": text}}, {"type": "record", "data": data}],
    }


def _receive(gateway, event):
    gateway.handle_event(json.dumps(event))


def _replies(ws):
    return [json.loads(item)["params"]["message"] for item in ws.sent]


def _index_text(library):
    return library.index_path.read_text(encoding="utf-8") if library.index_path.exists() else ""


def _index_entries(library):
    return [json.loads(line) for line in _index_text(library).splitlines() if line.strip()]


def _stored(library, ref):
    return (library.memory_dir / ref).read_bytes()


def _gateway_records(caplog):
    return [record for record in caplog.records if record.name == _GATEWAY_LOGGER]


def _gateway_record_logs(caplog):
    """Gateway log lines that mention the voice segment (never the construction banner)."""
    return [record for record in _gateway_records(caplog) if "record" in record.getMessage().lower()]


def _gateway_warnings(caplog):
    return [record for record in _gateway_records(caplog) if record.levelno == logging.WARNING]


def _gateway_text(caplog):
    return "\n".join(record.getMessage() for record in _gateway_records(caplog))


def _assert_no_leak(text, *, extra=()):
    lowered = text.lower()
    for token in (*_FORBIDDEN_TOKENS, *extra):
        assert token.lower() not in lowered


def test_wav_record_is_downloaded_and_imported_as_qq_reference(make_core, attach, tmp_path, fake_av):
    content = _wav()
    downloads = []

    def download(url):
        downloads.append(url)
        return content

    core = make_core()
    core.config = _enable_media(core)
    library = _library(tmp_path)
    gateway, ws = attach(core, downloader=download, media_library=library)
    url = "https://example.invalid/voice.silk?rkey=SECRET-RKEY&term=2"
    _receive(gateway, _record_event(url, file_size=999999999))
    _wait_for(gateway.coordinator.barrier)

    assert downloads == [url]
    digest = hashlib.sha256(content).hexdigest()
    ref = f"media/{_day()}/{digest}.wav"
    user = core.history()[0]
    assert user.text == "听语音"
    assert user.media_refs == (ref,)
    assert _stored(library, ref) == content

    indexed = library.lookup_many([ref])
    assert set(indexed) == {ref}
    assert (indexed[ref].source, indexed[ref].sha256, indexed[ref].mime) == ("qq", digest, "audio/wav")
    entries = _index_entries(library)
    assert entries and all(entry.get("source") == "qq" for entry in entries)
    assert entries[0]["path"] == ref
    _assert_no_leak(_index_text(library))
    assert base64.b64encode(content)[:32] not in _index_text(library).encode("ascii", "ignore")

    # The raw log keeps the local ref only; the main chain still answers.
    raw = (tmp_path / "profiles" / "raw_logs.jsonl").read_text(encoding="utf-8")
    _assert_no_leak(raw, extra=(url,))
    assert _replies(ws) == ["ok"]


@pytest.mark.parametrize("file_size", [0, 1, 10 ** 12, -5, "10485760", None], ids=[
    "zero", "tiny", "huge", "negative", "string", "missing",
])
def test_lying_file_size_never_decides_import(make_core, attach, tmp_path, fake_av, file_size):
    content = _wav(frames=16000)
    core = make_core()
    core.config = _enable_media(core)
    library = _library(tmp_path)
    gateway, ws = attach(core, downloader=lambda _: content, media_library=library)
    extra = {} if file_size is None else {"file_size": file_size}
    _receive(gateway, _record_event("https://example.invalid/voice", **extra))
    _wait_for(gateway.coordinator.barrier)

    ref = f"media/{_day()}/{hashlib.sha256(content).hexdigest()}.wav"
    assert core.history()[0].media_refs == (ref,)
    assert _stored(library, ref) == content, "the HTTP response bytes decide the stored size"
    assert library.lookup_many([ref])[ref].kind == "audio"
    assert _replies(ws) == ["ok"]


@pytest.mark.parametrize("payload", [_SILK_V3, _SILK_PLAIN, _SILK_QQ, _UNKNOWN], ids=[
    "silk-v3", "silk", "silk-qq-0x02", "unknown-magic",
])
def test_silk_and_unknown_magic_are_archived_unreadable(make_core, attach, tmp_path, fake_av, payload):
    core = make_core()
    core.config = _enable_media(core)
    library = _library(tmp_path)
    gateway, ws = attach(core, downloader=lambda _: payload, media_library=library)
    url = "https://example.invalid/voice.silk?rkey=SECRET-RKEY"
    _receive(gateway, _record_event(url, file_size=1234))
    _wait_for(gateway.coordinator.barrier)

    (ref,) = core.history()[0].media_refs
    digest = hashlib.sha256(payload).hexdigest()
    assert ref == f"media/{_day()}/{digest}.bin"
    assert _stored(library, ref) == payload, "the untouched original is archived verbatim"
    with pytest.raises(MediaError):
        library.read_bytes(ref)
    with pytest.raises(MediaError):
        library.read(ref)
    assert library.lookup_many([ref]) == {}
    (entry,) = _index_entries(library)
    assert entry["archived"] is True and entry["source"] == "qq" and entry["path"] == ref
    _assert_no_leak(_index_text(library))
    _assert_no_leak((tmp_path / "profiles" / "raw_logs.jsonl").read_text(encoding="utf-8"), extra=(url,))
    assert _replies(ws) == ["ok"]


@pytest.mark.parametrize("mode", ["raises", "str", "none", "bytearray"], ids=[
    "raises", "non-bytes-str", "non-bytes-none", "non-bytes-bytearray",
])
def test_download_failure_yields_no_ref_and_one_desensitized_warning(
    make_core, attach, tmp_path, fake_av, caplog, mode,
):
    url = "https://example.invalid/voice.silk?rkey=SECRET-RKEY"
    downloads = []

    def download(requested):
        downloads.append(requested)
        if mode == "raises":
            raise OSError(f"private diagnostic: {requested} data:audio/wav;base64,AAAA")
        if mode == "str":
            return "not-bytes"
        if mode == "none":
            return None
        return bytearray(_wav())

    core = make_core()
    core.config = _enable_media(core)
    library = _library(tmp_path)
    gateway, ws = attach(core, downloader=download, media_library=library)
    with caplog.at_level(logging.INFO, logger=_GATEWAY_LOGGER):
        _receive(gateway, _record_event(url))
    _wait_for(gateway.coordinator.barrier)

    assert downloads == [url]
    user = core.history()[0]
    assert user.text == "听语音" and user.media_refs == ()
    assert _replies(ws) == ["ok"]
    # 降级纪律：剥离直读 + 占位文本进请求 + 恰 1 条脱敏 WARNING；raw_logs 一个字节都不带占位。
    request_text = core.client.call_log[0][2]
    assert AUDIO_UNAVAILABLE_PLACEHOLDER in request_text
    assert request_text.count(AUDIO_UNAVAILABLE_PLACEHOLDER) == 1
    raw = (tmp_path / "profiles" / "raw_logs.jsonl").read_text(encoding="utf-8")
    assert AUDIO_UNAVAILABLE_PLACEHOLDER not in raw
    assert core.client.call_log[0][0] == core.context_builder.system_instruction
    assert all(AUDIO_UNAVAILABLE_PLACEHOLDER not in row["text"] for row in core.client.call_log[0][1])
    warnings = _gateway_warnings(caplog)
    assert len(warnings) == 1
    assert "failed to save QQ record" in warnings[0].getMessage()
    assert len(_gateway_record_logs(caplog)) == 1
    _assert_no_leak(_gateway_text(caplog), extra=(url, "private diagnostic", "听语音"))
    assert not library.index_path.exists()
    media_root = tmp_path / "profiles" / "media"
    assert not media_root.exists() or not list(media_root.rglob("*"))


@pytest.mark.parametrize("data", [
    "not-a-dict", {"file": "voice.silk"}, {"url": ""}, {"url": 42}, {"url": None}, {},
], ids=["string-data", "no-url", "empty-url", "non-str-url", "none-url", "empty-dict"])
def test_record_segment_without_usable_url_is_skipped(make_core, attach, tmp_path, fake_av, caplog, data):
    core = make_core()
    core.config = _enable_media(core)
    library = _library(tmp_path)
    gateway, ws = attach(core, downloader=_unexpected, media_library=library)
    event = {
        "post_type": "message", "message_type": "private", "user_id": 1,
        "message": [{"type": "text", "data": {"text": "听语音"}}, {"type": "record", "data": data}],
    }
    with caplog.at_level(logging.INFO, logger=_GATEWAY_LOGGER):
        _receive(gateway, event)
    _wait_for(gateway.coordinator.barrier)

    user = core.history()[0]
    assert user.text == "听语音" and user.media_refs == ()
    assert _replies(ws) == ["ok"]
    assert not library.index_path.exists()
    # 降级同样要留痕：恰 1 条脱敏 WARNING + 占位符进请求文本，raw_logs 不带占位。
    logs = _gateway_record_logs(caplog)
    assert len(logs) == 1
    assert logs[0].levelno == logging.WARNING
    assert "QQ record has no usable URL" in logs[0].getMessage()
    assert len(_gateway_warnings(caplog)) == 1
    _assert_no_leak(_gateway_text(caplog), extra=("听语音",))
    assert AUDIO_UNAVAILABLE_PLACEHOLDER in core.client.call_log[0][2]
    assert AUDIO_UNAVAILABLE_PLACEHOLDER not in (
        tmp_path / "profiles" / "raw_logs.jsonl"
    ).read_text(encoding="utf-8")


def test_pure_voice_message_that_degrades_is_still_submitted(make_core, attach, tmp_path, fake_av, caplog):
    """纯语音消息降级时不得被静默吞掉：仍须提交本轮并把占位符送进请求文本。"""
    core = make_core()
    core.config = _enable_media(core)
    library = _library(tmp_path)
    gateway, ws = attach(core, downloader=_unexpected, media_library=library)
    event = {
        "post_type": "message", "message_type": "private", "user_id": 1,
        "message": [{"type": "record", "data": {}}],
    }
    with caplog.at_level(logging.INFO, logger=_GATEWAY_LOGGER):
        _receive(gateway, event)
    _wait_for(gateway.coordinator.barrier)

    assert _replies(ws) == ["ok"]
    user = core.history()[0]
    assert user.text == "" and user.media_refs == ()
    request_text = core.client.call_log[0][2]
    assert AUDIO_UNAVAILABLE_PLACEHOLDER in request_text
    assert AUDIO_UNAVAILABLE_PLACEHOLDER not in (
        tmp_path / "profiles" / "raw_logs.jsonl"
    ).read_text(encoding="utf-8")
    assert len(_gateway_warnings(caplog)) == 1


@pytest.mark.parametrize("excluded_by", ["model", "media"])
@pytest.mark.parametrize("has_url", [True, False], ids=["url", "missing-url"])
def test_undeclared_audio_is_silent_for_pure_and_mixed_messages(
    make_core, attach, tmp_path, caplog, excluded_by, has_url,
):
    core = make_core()
    cfg = _enable_media(core)
    if excluded_by == "model":
        core.config = replace(cfg, models=replace(cfg.models, main_chat_input=("image",)))
    else:
        core.config = replace(cfg, media=replace(cfg.media, input=("image",)))
    library = _library(tmp_path)
    gateway, ws = attach(core, downloader=_unexpected, media_library=library)
    event = _record_event("https://example.invalid/voice")
    record = event["message"][1]
    if not has_url:
        record["data"].pop("url")

    caplog.clear()
    with caplog.at_level(logging.DEBUG, logger=_GATEWAY_LOGGER):
        _receive(gateway, {**event, "message": [record]})
        _wait_for(gateway.coordinator.barrier)
        assert not core.history() and not core.client.call_log and not ws.sent
        _receive(gateway, event)
        _wait_for(gateway.coordinator.barrier)

    user, _ = core.history()
    assert user.text == "听语音" and user.media_refs == ()
    (call,) = core.client.call_log
    assert AUDIO_UNAVAILABLE_PLACEHOLDER not in call[2]
    assert _replies(ws) == ["ok"]
    assert _gateway_records(caplog) == []
    assert not library.index_path.exists()
    assert not (library.memory_dir / "media").exists()


@pytest.mark.parametrize("extra_bytes", [0, 1], ids=["at-limit", "over-limit"])
def test_default_record_download_respects_audio_limit(
    make_core, attach, tmp_path, fake_av, monkeypatch, caplog, extra_bytes,
):
    content = _wav()
    limit = len(content) - extra_bytes
    core = make_core()
    cfg = _enable_media(core)
    core.config = replace(cfg, media=replace(cfg.media, max_audio_bytes=limit))
    library = _library(tmp_path, max_audio_bytes=limit)
    url = "https://example.invalid/voice?rkey=" + "private-test-value"
    reads = []

    class Response(io.BytesIO):
        def read(self, size=-1):
            reads.append(size)
            return super().read(size)

    monkeypatch.setattr("urllib.request.urlopen", lambda url, timeout: Response(content))
    gateway, ws = attach(core, downloader=None, media_library=library)
    event = _record_event(url)
    event["message"] = event["message"][1:]
    _receive(gateway, event)
    _wait_for(gateway.coordinator.barrier)

    assert reads and all(0 < size <= limit + 1 for size in reads)
    assert _replies(ws) == ["ok"]
    user = core.history()[0]
    raw = (library.memory_dir / "raw_logs.jsonl").read_text(encoding="utf-8")
    _assert_no_leak(raw + _gateway_text(caplog) + _index_text(library), extra=(url, "private-test-value"))
    assert AUDIO_UNAVAILABLE_PLACEHOLDER not in raw
    if extra_bytes:
        assert user.text == "" and user.media_refs == ()
        assert AUDIO_UNAVAILABLE_PLACEHOLDER in core.client.call_log[0][2]
        assert _gateway_warnings(caplog)
        assert not library.index_path.exists()
        assert not (library.memory_dir / "media").exists()
    else:
        (ref,) = user.media_refs
        assert _stored(library, ref) == content
        assert library.lookup_many([ref])[ref].mime == "audio/wav"


def test_media_disabled_ignores_record_segment_entirely(make_core, attach, tmp_path, caplog):
    core = make_core()
    assert core.config.media.enabled is False
    gateway, ws = attach(core, downloader=_unexpected)
    assert gateway.media_library is None
    with caplog.at_level(logging.INFO, logger=_GATEWAY_LOGGER):
        _receive(gateway, _record_event("https://example.invalid/voice.silk?rkey=SECRET-RKEY", file_size=10))
    _wait_for(gateway.coordinator.barrier)

    user = core.history()[0]
    assert user.text == "听语音" and user.media_refs == ()
    assert _replies(ws) == ["ok"]
    assert _gateway_record_logs(caplog) == []
    assert _gateway_warnings(caplog) == []
    assert not (tmp_path / "profiles" / "media").exists()
