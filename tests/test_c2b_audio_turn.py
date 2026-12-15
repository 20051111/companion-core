"""C2b 端到端：本轮语音直读 / 内存转码 / 降级占位（离线、零网络、零真实模型与零真实 PyAV）。

覆盖 ``app/session.py`` 的音频闸门接线：能力声明唯一来源、已声明模态的直读与转码、
未产出可发送音频时的 ``AUDIO_UNAVAILABLE_PLACEHOLDER`` 请求内通道（绝不进 ``raw_logs``）、
以及未声明音频时的 C2a 逐字节兼容。所有工作区都在 ``tmp_path``，PyAV 与 ``audio_to_wav``
一律为受控替身，仓库真实 ``memory/`` 与 ``data/`` 从不被触碰。
"""

from __future__ import annotations

import io
import logging
import sys
import threading
import wave
from concurrent.futures import Future
from contextlib import contextmanager
from dataclasses import replace
from fractions import Fraction
from pathlib import Path
from types import SimpleNamespace

import pytest

import app.session as session_module
from app.capabilities import MEDIA_IN_AUDIO, MEDIA_IN_IMAGE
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
from app.session import TurnCoordinator
from app.store import Store
from tests.test_media_library import _png

_TEMPLATE = Path(__file__).resolve().parents[1] / "config.example.yaml"
_CLOCK = 1765121400


def _clock():
    return _CLOCK


def _wav(frames=8000, rate=8000):
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as handle:
        handle.setparams((1, 2, rate, 0, "NONE", "not compressed"))
        handle.writeframes(bytes(frames))
    return buffer.getvalue()


def _amr(frames=2):
    """A structurally valid narrow-band AMR payload (mode 8 frames), never decoded for real."""
    return b"#!AMR\n" + (bytes([0x40]) + bytes(5)) * frames


_SILK = b"#!SILK_V3" + bytes(64)


def _wait_for(action):
    result = Future()

    def run():
        try:
            result.set_result(action())
        except BaseException as exc:  # noqa: BLE001 - re-raised in the calling thread
            result.set_exception(exc)

    threading.Thread(target=run, daemon=True).start()
    return result.result(timeout=10)


@pytest.fixture
def fake_av(monkeypatch):
    """Controlled PyAV stub: metadata only, never a real demuxer, decoder or encoder."""
    stream = SimpleNamespace(duration=8000, time_base=Fraction(1, 8000))

    @contextmanager
    def open_buffer(buffer, *, mode, format, options):
        assert isinstance(buffer, io.BytesIO) and mode == "r"
        assert options["protocol_whitelist"] == "none"
        yield SimpleNamespace(streams=SimpleNamespace(audio=[stream], video=[]), duration=1000000)

    monkeypatch.setitem(sys.modules, "av", SimpleNamespace(open=open_buffer, time_base=1000000))
    return SimpleNamespace(stream=stream)


@contextmanager
def _build_core(root, replies, *, main_input=("image", "audio"),
                capabilities=frozenset({MEDIA_IN_IMAGE, MEDIA_IN_AUDIO})):
    memory = root / "memory"
    memory.mkdir(parents=True, exist_ok=True)
    (memory / "SOUL.md").write_text("静态角色", encoding="utf-8")
    (memory / "USER.md").write_text("静态档案", encoding="utf-8")
    cfg = load_config(_TEMPLATE, repo_root=root)
    cfg = replace(
        cfg,
        paths=replace(cfg.paths, memory_dir=str(memory)),
        models=replace(cfg.models, main_chat_thinking_effort="none", main_chat_input=main_input),
        media=replace(cfg.media, enabled=True),
    )
    raw_log = RawLog(memory / "raw_logs.jsonl", clock=_clock)
    embedder = FakeEmbedder(8)
    client = FakeClient(replies, capabilities=capabilities)
    purify = FakeClient(["[]"])
    library = MediaLibrary(memory, clock=_clock)
    with Store(cfg.paths.db_path, categories=cfg.pager.categories, clock=_clock) as store:
        retriever = Retriever(store=store, embedder=embedder, retrieval_cfg=cfg.retrieval, clock=_clock)
        builder = ContextBuilder(
            raw_log=raw_log, store=store, retriever=retriever, memory_dir=memory,
            timezone_name=cfg.timezone, clock=_clock, media_placeholder=True,
        )
        pager = MemoryPager(
            raw_log=raw_log, store=store, embedder=embedder, client=purify,
            config=cfg, clock=_clock, purify_instruction=PURIFY_INSTRUCTION,
            media_library=library,
        )
        yield CompanionCore(
            config=cfg, raw_log=raw_log, store=store, retriever=retriever, context_builder=builder,
            client=client, pager=pager, purify_client=purify, clock=_clock, media_library=library,
        )


@contextmanager
def _coordinator(core, **kwargs):
    coordinator = TurnCoordinator(core, base_window=0.0, media_library=core.media_library, **kwargs)
    try:
        yield coordinator
    finally:
        _wait_for(coordinator.close)


def _session_warnings(caplog):
    return [
        record.getMessage() for record in caplog.records
        if record.name == "app.session" and record.levelno == logging.WARNING
    ]


def _raw_text(core):
    return core.raw_log.path.read_text(encoding="utf-8")


# ---------------------------------------------------------------------------
# 1. 已声明音频：原字节直读
# ---------------------------------------------------------------------------


def test_declared_wav_audio_reaches_chat_rich_untouched(tmp_path, fake_av, caplog):
    caplog.set_level(logging.WARNING, logger="app.session")
    payload = _wav()
    with _build_core(tmp_path, ("ok",)) as core:
        library = core.media_library
        ref = library.import_qq_record(payload)
        with _coordinator(core) as coordinator:
            coordinator.submit("听语音", [ref])
            _wait_for(coordinator.barrier)

        assert core.client.calls == 1 and not core.client.call_log
        _system, _history, media, user_text = core.client.rich_calls[0]
        assert media == ({"kind": "audio", "data": payload, "mime": "audio/wav"},)
        assert AUDIO_UNAVAILABLE_PLACEHOLDER not in user_text
        assert core._rich_request == ()
        assert _session_warnings(caplog) == []
        assert [message.media_refs for message in core.raw_log.read_all()] == [(ref,), ()]
        assert AUDIO_UNAVAILABLE_PLACEHOLDER not in _raw_text(core)


def test_image_and_audio_keep_input_order(tmp_path, fake_av):
    with _build_core(tmp_path, ("ok",)) as core:
        library = core.media_library
        image = library.import_bytes(_png()).path
        audio = library.import_qq_record(_wav())
        with _coordinator(core) as coordinator:
            coordinator.submit("看图听语音", [image, audio])
            _wait_for(coordinator.barrier)

        media = core.client.rich_calls[0][2]
        assert [item["kind"] for item in media] == ["image", "audio"]
        assert media[1]["mime"] == "audio/wav"


# ---------------------------------------------------------------------------
# 2. 非白名单格式：内存转码
# ---------------------------------------------------------------------------


def test_non_whitelist_audio_is_transcoded_to_wav_in_memory(tmp_path, fake_av, monkeypatch):
    payload = _amr()
    transcoded = _wav(frames=160)
    seen = []

    def fake_transcode(data):
        seen.append(data)
        return transcoded

    monkeypatch.setattr(session_module, "audio_to_wav", fake_transcode)
    with _build_core(tmp_path, ("ok",)) as core:
        library = core.media_library
        ref = library.import_qq_record(payload)
        assert library.lookup_many([ref])[ref].mime == "audio/amr"
        with _coordinator(core) as coordinator:
            coordinator.submit("听语音", [ref])
            _wait_for(coordinator.barrier)

        assert seen == [payload]  # 原字节进转码器，绝不落盘
        media = core.client.rich_calls[0][2]
        assert media == ({"kind": "audio", "data": transcoded, "mime": "audio/wav"},)
        assert AUDIO_UNAVAILABLE_PLACEHOLDER not in core.client.rich_calls[0][3]


def test_transcode_failure_degrades_to_placeholder(tmp_path, fake_av, monkeypatch, caplog):
    caplog.set_level(logging.WARNING, logger="app.session")

    def failing(data):
        raise MediaError("audio metadata unavailable")

    monkeypatch.setattr(session_module, "audio_to_wav", failing)
    with _build_core(tmp_path, ("ok",)) as core:
        library = core.media_library
        ref = library.import_qq_record(_amr())
        with _coordinator(core) as coordinator:
            coordinator.submit("听语音", [ref])
            _wait_for(coordinator.barrier)

        assert core.client.calls == 1 and not core.client.rich_calls
        request_text = core.client.call_log[0][2]
        assert request_text.count(AUDIO_UNAVAILABLE_PLACEHOLDER) == 1
        assert AUDIO_UNAVAILABLE_PLACEHOLDER not in _raw_text(core)
        assert len(_session_warnings(caplog)) == 1


# ---------------------------------------------------------------------------
# 3. 归档原件（SILK）与能力不匹配：降级但不留零回复
# ---------------------------------------------------------------------------


def test_archived_voice_original_degrades_without_reading_bytes(tmp_path, fake_av, caplog):
    caplog.set_level(logging.WARNING, logger="app.session")
    with _build_core(tmp_path, ("ok",)) as core:
        library = core.media_library
        ref = library.import_qq_record(_SILK)
        assert ref.endswith(".bin")
        with _coordinator(core) as coordinator:
            coordinator.submit("听语音", [ref])
            _wait_for(coordinator.barrier)

        assert core.client.calls == 1 and not core.client.rich_calls
        assert AUDIO_UNAVAILABLE_PLACEHOLDER in core.client.call_log[0][2]
        assert AUDIO_UNAVAILABLE_PLACEHOLDER not in _raw_text(core)
        assert len(_session_warnings(caplog)) == 1
        assert "invalid_file" in _session_warnings(caplog)[0]


def test_undeclared_audio_capability_degrades_to_placeholder(tmp_path, fake_av, caplog):
    """声明了配置但主模型能力集不含音频 → 闸门拒绝 → 占位符进请求文本。"""
    caplog.set_level(logging.WARNING, logger="app.session")
    with _build_core(tmp_path, ("ok",), capabilities=frozenset({MEDIA_IN_IMAGE})) as core:
        library = core.media_library
        ref = library.import_qq_record(_wav())
        with _coordinator(core) as coordinator:
            coordinator.submit("听语音", [ref])
            _wait_for(coordinator.barrier)

        assert core.client.calls == 1 and not core.client.rich_calls
        assert AUDIO_UNAVAILABLE_PLACEHOLDER in core.client.call_log[0][2]
        assert AUDIO_UNAVAILABLE_PLACEHOLDER not in _raw_text(core)


def test_gateway_note_and_gate_note_collapse_into_one_placeholder(tmp_path, fake_av):
    with _build_core(tmp_path, ("ok",)) as core:
        library = core.media_library
        ref = library.import_qq_record(_SILK)
        with _coordinator(core) as coordinator:
            coordinator.submit("听语音", [ref], media_note=AUDIO_UNAVAILABLE_PLACEHOLDER)
            _wait_for(coordinator.barrier)

        request_text = core.client.call_log[0][2]
        assert request_text.count(AUDIO_UNAVAILABLE_PLACEHOLDER) == 1


def test_note_never_leaks_into_the_next_turn(tmp_path, fake_av):
    with _build_core(tmp_path, ("ok", "ok2")) as core:
        library = core.media_library
        ref = library.import_qq_record(_SILK)
        with _coordinator(core) as coordinator:
            coordinator.submit("听语音", [ref])
            _wait_for(coordinator.barrier)
            coordinator.submit("纯文字")
            _wait_for(coordinator.barrier)

        assert AUDIO_UNAVAILABLE_PLACEHOLDER in core.client.call_log[0][2]
        assert AUDIO_UNAVAILABLE_PLACEHOLDER not in core.client.call_log[1][2]
        assert AUDIO_UNAVAILABLE_PLACEHOLDER not in _raw_text(core)


# ---------------------------------------------------------------------------
# 4. 未声明音频：C2a 逐字节兼容（无索引查询、无占位符）
# ---------------------------------------------------------------------------


def test_audio_not_declared_keeps_c2a_behaviour(tmp_path, fake_av, monkeypatch, caplog):
    caplog.set_level(logging.WARNING, logger="app.session")
    lookups = []

    with _build_core(tmp_path, ("ok",), main_input=("image",)) as core:
        library = core.media_library
        real_lookup = library.lookup_many

        def observe(refs):
            lookups.append(tuple(refs))
            return real_lookup(refs)

        monkeypatch.setattr(library, "lookup_many", observe)
        # Pager index accounting is independent of the turn's input gate.
        monkeypatch.setattr(core.pager, "evict", lambda: None)
        ref = library.import_qq_record(_wav())
        with _coordinator(core) as coordinator:
            coordinator.submit("听语音", [ref])
            _wait_for(coordinator.barrier)

        assert lookups == []  # 未声明音频时不做任何索引查询
        assert core.client.calls == 1 and not core.client.rich_calls
        assert AUDIO_UNAVAILABLE_PLACEHOLDER not in core.client.call_log[0][2]
        warning, = _session_warnings(caplog)
        assert warning.startswith("Turn media stripped (1 rejected, 0 non-image; reasons: ")
