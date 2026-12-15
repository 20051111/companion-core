"""C2a acceptance: current-turn media direct read, history placeholders, QQ ingestion.

Everything is offline and isolated: ``tmp_path`` only, ``FakeClient`` / ``FakeEmbedder``,
zero network, zero real LLM and zero real embedding weights. The real
``memory/`` and ``data/`` directories of the repository are never touched.
"""

import base64
import hashlib
import json
import logging
import random
import threading
from concurrent.futures import Future
from contextlib import contextmanager
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

import app.media as media_module
import app.session as session_module
from app.adapters.qq_gateway import QQGateway
from app.capabilities import MEDIA_IN_IMAGE, MEDIA_STRIPPED_NOTICE
from app.cli_chat import PURIFY_INSTRUCTION
from app.config import load_config
from app.context_builder import ContextBuilder
from app.core import CompanionCore
from app.embedder import FakeEmbedder
from app.llm import FakeClient
from app.media import (
    HISTORY_MEDIA_PLACEHOLDER,
    QQ_FACE_PLACEHOLDER,
    MediaCandidate,
    MediaLibrary,
    MediaRecord,
)
from app.memory_pager import MemoryPager
from app.rawlog import RawLog
from app.retrieval import Retriever
from app.session import TurnCoordinator
from app.store import Store
from tests.test_media_library import _png

_TEMPLATE = Path(__file__).resolve().parents[1] / "config.example.yaml"
_IMAGE = {"kind": "image", "data": _png(), "mime": "image/png"}


def _clock():
    return 1765121400


def _forbidden(*args, **kwargs):
    pytest.fail("a media operation ran while it must not")


def _wait_for(action):
    result = Future()

    def run():
        try:
            result.set_result(action())
        except BaseException as exc:  # noqa: BLE001 - re-raised in the calling thread
            result.set_exception(exc)

    threading.Thread(target=run, daemon=True).start()
    return result.result(timeout=10)


@contextmanager
def _build_core(root, replies, *, media=False, thinking="none", capabilities=frozenset(),
                main_input=("image",), fallback_client=None):
    """A fully offline core whose memory directory is ``root / "memory"``."""
    memory = root / "memory"
    memory.mkdir(parents=True, exist_ok=True)
    (memory / "SOUL.md").write_text("静态角色", encoding="utf-8")
    (memory / "USER.md").write_text("静态档案", encoding="utf-8")
    cfg = load_config(_TEMPLATE, repo_root=root)
    cfg = replace(
        cfg,
        paths=replace(cfg.paths, memory_dir=str(memory)),
        models=replace(
            cfg.models, main_chat_thinking_effort=thinking, main_chat_input=main_input,
        ),
        media=replace(cfg.media, enabled=media),
    )
    if fallback_client is not None:
        cfg = replace(cfg, fallback=replace(cfg.fallback, enabled=True))
    raw_log = RawLog(memory / "raw_logs.jsonl", clock=_clock)
    embedder = FakeEmbedder(8)
    client = FakeClient(replies, capabilities=capabilities)
    purify = FakeClient(["[]"])
    library = MediaLibrary(memory, clock=_clock) if media else None
    with Store(cfg.paths.db_path, categories=cfg.pager.categories, clock=_clock) as store:
        retriever = Retriever(store=store, embedder=embedder, retrieval_cfg=cfg.retrieval, clock=_clock)
        builder = ContextBuilder(
            raw_log=raw_log, store=store, retriever=retriever, memory_dir=memory,
            timezone_name=cfg.timezone, clock=_clock,
            media_placeholder=cfg.media.enabled, bubble_contract=thinking != "none",
        )
        pager = MemoryPager(
            raw_log=raw_log, store=store, embedder=embedder, client=purify,
            config=cfg, clock=_clock, purify_instruction=PURIFY_INSTRUCTION,
            media_library=library,
        )
        yield CompanionCore(
            config=cfg, raw_log=raw_log, store=store, retriever=retriever,
            context_builder=builder, client=client, pager=pager, purify_client=purify,
            clock=_clock, fallback_client=fallback_client, media_library=library,
        )


@contextmanager
def _coordinator(core, **kwargs):
    coordinator = TurnCoordinator(core, base_window=0.0, **kwargs)
    try:
        yield coordinator
    finally:
        _wait_for(coordinator.close)


def _transcript(core):
    return [(message.role, message.text) for message in core.raw_log.read_all()]


def _session_warnings(caplog):
    return [
        record.getMessage() for record in caplog.records
        if record.name == "app.session" and record.levelno == logging.WARNING
    ]


def _history(call):
    return [(item["role"], item["text"]) for item in call[1]]


# ---------------------------------------------------------------------------
# 1. The gate has a real runtime caller and the current turn reaches chat_rich.
# ---------------------------------------------------------------------------


def test_gate_media_has_a_real_runtime_caller(tmp_path, monkeypatch):
    with _build_core(tmp_path, ("ok",), media=True, capabilities={MEDIA_IN_IMAGE}) as core:
        library = core.media_library
        record = library.import_bytes(_png())
        calls = []
        real_gate = session_module.gate_media

        def spy(candidates, **kwargs):
            calls.append((tuple(candidates), kwargs))
            return real_gate(candidates, **kwargs)

        monkeypatch.setattr(session_module, "gate_media", spy)
        with _coordinator(core, media_library=library) as coordinator:
            coordinator.submit("看图", [record.path])
            _wait_for(coordinator.barrier)

        assert len(calls) == 1
        candidates, kwargs = calls[0]
        assert candidates == (MediaCandidate(kind="image", path=record.path),)
        # The coordinator aggregates the outcome itself, so the gate's per-candidate WARNING
        # is switched off for this call; everything else is the untouched C1 contract.
        assert set(kwargs) == {"config", "main_input_capabilities", "library", "log_rejections"}
        assert kwargs["log_rejections"] is False
        assert kwargs["config"] is core.config
        assert kwargs["library"] is library
        assert kwargs["main_input_capabilities"] == core.main_input_capabilities


@pytest.mark.parametrize("inject_library", [True, False], ids=["injected", "inherited-from-core"])
def test_current_turn_image_bytes_reach_chat_rich(tmp_path, inject_library):
    with _build_core(tmp_path, ("ok",), media=True, capabilities={MEDIA_IN_IMAGE}) as core:
        library = core.media_library
        record = library.import_bytes(_png())
        kwargs = {"media_library": library} if inject_library else {}
        with _coordinator(core, **kwargs) as coordinator:
            assert coordinator._media_library is library
            coordinator.submit("看图", [record.path])
            _wait_for(coordinator.barrier)

        assert core.client.calls == 1 and not core.client.call_log
        system_instruction, history, media, user_text = core.client.rich_calls[0]
        assert media == (_IMAGE,)
        assert history == ()
        assert user_text.splitlines()[-1] == "看图"
        # The live row keeps its own path: no placeholder for the turn's own input.
        assert HISTORY_MEDIA_PLACEHOLDER not in user_text
        assert system_instruction == core.context_builder.system_instruction
        # The rich request never leaks into the next turn.
        assert core._rich_request == ()
        assert _transcript(core) == [("user", "看图"), ("assistant", "ok")]
        assert [message.media_refs for message in core.raw_log.read_all()] == [(record.path,), ()]


def test_batch_keeps_input_order_and_live_rows_are_not_placeholders(tmp_path):
    with _build_core(tmp_path, ("ok",), media=True, capabilities={MEDIA_IN_IMAGE}) as core:
        library = core.media_library
        first = library.import_bytes(_png(3, 2))
        second = library.import_bytes(_png(4, 5))
        coordinator = TurnCoordinator(core, base_window=10.0, media_library=library)
        try:
            coordinator.submit("甲", [first.path])
            coordinator.submit("乙", [second.path, first.path])
            _wait_for(coordinator.barrier)
        finally:
            _wait_for(coordinator.close)

        _, history, media, user_text = core.client.rich_calls[0]
        assert [item["data"] for item in media] == [_png(3, 2), _png(4, 5), _png(3, 2)]
        assert user_text.splitlines()[-1] == "乙"
        # The earlier row of the same batch is live input, so it carries no placeholder.
        assert [item["role"] for item in history] == ["user"]
        assert history[0]["text"].endswith("甲")
        assert all(HISTORY_MEDIA_PLACEHOLDER not in item["text"] for item in history)


# ---------------------------------------------------------------------------
# 2. Gate short-circuits: config off / capability missing / invalid file.
# ---------------------------------------------------------------------------


def test_config_disabled_short_circuits_before_gate_and_library(tmp_path, monkeypatch, caplog):
    caplog.set_level(logging.WARNING, logger="app.session")
    root = tmp_path / "disabled"
    root.mkdir()
    with monkeypatch.context() as patch:
        patch.setattr(session_module, "gate_media", _forbidden)
        patch.setattr(media_module, "_open_at", _forbidden)
        patch.setattr(CompanionCore, "main_input_capabilities", _forbidden)
        for name in ("lookup_many", "read", "read_bytes", "_read", "_reference", "import_bytes", "import_file"):
            patch.setattr(MediaLibrary, name, _forbidden)
        with _build_core(root, ("ok",), media=False, capabilities={MEDIA_IN_IMAGE}) as core:
            library = MediaLibrary(root / "memory", clock=_clock)  # construction alone does no IO
            with _coordinator(core, media_library=library) as coordinator:
                coordinator.submit("看图", ["memory/media/2020-01-01/legacy.png"])
                _wait_for(coordinator.barrier)

            assert core.client.calls == 1 and not core.client.rich_calls
            assert core.client.call_log[0][2].splitlines()[-1] == "看图"
            assert core._rich_request == ()
            assert HISTORY_MEDIA_PLACEHOLDER not in core.client.call_log[0][2]
            assert _transcript(core) == [("user", "看图"), ("assistant", "ok")]
    assert _session_warnings(caplog) == []
    assert not (root / "memory" / "media").exists()


@pytest.mark.parametrize(("state", "reason"), [
    ("capability-missing", "unsupported_capability"),
    ("input-not-declared", "input_not_allowed"),
    ("invalid-file", "invalid_file"),
])
def test_rejected_media_is_stripped_with_one_safe_warning(tmp_path, monkeypatch, caplog, state, reason):
    caplog.set_level(logging.WARNING, logger="app.session")
    capabilities = frozenset() if state == "capability-missing" else {MEDIA_IN_IMAGE}
    main_input = () if state == "input-not-declared" else ("image",)
    with _build_core(tmp_path, ("ok",), media=True, capabilities=capabilities,
                     main_input=main_input) as core:
        library = core.media_library
        ref = library.import_bytes(_png()).path  # A canonical ref with a real index entry.
        path = library.memory_dir / ref
        if state == "invalid-file":
            # Leave the declaration and index valid, but put a non-image at the indexed path.
            path.write_bytes(b"not a PNG: private.example rkey=SECRET-TOKEN base64,c2VjcmV0")
        lookups, opened, rich_reads, checks = [], [], [], []
        lookup_many, open_at, read_bytes = library.lookup_many, media_module._open_at, library.read_bytes
        read_capabilities = core.main_input_capabilities

        def observe_lookup(refs):
            lookups.append(tuple(refs))
            return lookup_many(refs)

        def observe_open(path, *args, **kwargs):
            opened.append(path)
            return open_at(path, *args, **kwargs)

        def observe_read(ref):
            rich_reads.append(ref)
            return read_bytes(ref)

        def observe_capabilities():
            checks.append(None)
            return read_capabilities()

        monkeypatch.setattr(library, "lookup_many", observe_lookup)
        monkeypatch.setattr(media_module, "_open_at", observe_open)
        monkeypatch.setattr(library, "read_bytes", observe_read)
        monkeypatch.setattr(core, "main_input_capabilities", observe_capabilities)
        # Pager index accounting is independent of the coordinator's input gates.
        monkeypatch.setattr(core.pager, "evict", lambda: None)
        with _coordinator(core, media_library=library) as coordinator:
            coordinator.submit("正文内容", [ref])
            _wait_for(coordinator.barrier)

        # The main chain never breaks: plain text only, no rich request.
        assert core.client.calls == 1 and not core.client.rich_calls
        assert core.client.call_log[0][2].splitlines()[-1] == "正文内容"
        assert core._rich_request == ()
        assert _transcript(core) == [("user", "正文内容"), ("assistant", "ok")]
        assert core.raw_log.read_all()[0].media_refs == (ref,)
        assert not rich_reads  # Rejection must not load bytes for model dispatch.
        if state == "invalid-file":
            assert path in opened  # The earlier gates passed, so the real file check ran.
        else:
            assert lookups == opened == []  # Do not even open index.jsonl before these gates pass.
        if state == "input-not-declared":
            assert not checks
        else:
            assert checks

    warnings = _session_warnings(caplog)
    assert len(warnings) == 1
    message = warnings[0]
    assert message == f"Turn media stripped (1 rejected, 0 non-image; reasons: {reason})"
    for leaked in ("正文内容", "SECRET-TOKEN", "private.example", "http", "base64", ".png"):
        assert leaked not in message


def test_non_image_accepted_media_is_stripped_before_the_model(tmp_path, monkeypatch, caplog):
    caplog.set_level(logging.WARNING, logger="app.session")
    from dataclasses import asdict

    from app.media import MediaAcceptance, MediaGateResult

    with _build_core(tmp_path, ("ok",), media=True, capabilities={MEDIA_IN_IMAGE}) as core:
        library = core.media_library
        record = library.import_bytes(_png())
        audio = MediaRecord(**{
            **asdict(record), "kind": "audio", "mime": "audio/wav",
            "duration_seconds": 1.0, "width": None, "height": None,
        })
        monkeypatch.setattr(
            session_module, "gate_media",
            lambda *args, **kwargs: MediaGateResult(
                (MediaAcceptance(0, audio), MediaAcceptance(1, record)), (),
            ),
        )
        with _coordinator(core, media_library=library) as coordinator:
            coordinator.submit("语音", [record.path])
            _wait_for(coordinator.barrier)

        # llm._validate_media only accepts images, so the audio element must never be sent.
        assert core.client.rich_calls[0][2] == (_IMAGE,)
    warnings = _session_warnings(caplog)
    assert len(warnings) == 1
    assert warnings[0].startswith("Turn media stripped (0 rejected, 1 non-image; reasons: ")


# ---------------------------------------------------------------------------
# 3. Fallback strips the media and announces it.
# ---------------------------------------------------------------------------


def test_active_fallback_receives_stripped_notice_and_no_bytes(tmp_path):
    fallback = FakeClient(("fallback",))
    with _build_core(tmp_path, ("main",), media=True, capabilities={MEDIA_IN_IMAGE},
                     fallback_client=fallback) as core:
        library = core.media_library
        record = library.import_bytes(_png())
        core.fallback_active = 1
        with _coordinator(core, media_library=library) as coordinator:
            coordinator.submit("看图", [record.path])
            _wait_for(coordinator.barrier)

        assert core.client.calls == 0 and not core.client.rich_calls
        assert not fallback.rich_calls
        (system_instruction, history, user_text), = fallback.call_log
        assert system_instruction == core.context_builder.system_instruction
        assert history == ()
        assert user_text.startswith(MEDIA_STRIPPED_NOTICE + "\n")
        assert user_text.splitlines()[-1] == "看图"
        assert "base64" not in user_text and "data:" not in user_text
        assert _transcript(core)[-1] == ("assistant", "fallback")


# ---------------------------------------------------------------------------
# 4. History and pending media: placeholder only, never re-sent.
# ---------------------------------------------------------------------------


def test_history_media_rows_render_placeholder_and_are_never_resent(tmp_path):
    with _build_core(tmp_path, ("ok", "ok2"), media=True, capabilities={MEDIA_IN_IMAGE}) as core:
        library = core.media_library
        record = library.import_bytes(_png())
        with _coordinator(core, media_library=library) as coordinator:
            coordinator.submit("第一张", [record.path])
            _wait_for(coordinator.barrier)
            coordinator.submit("纯文字")
            _wait_for(coordinator.barrier)

        assert len(core.client.rich_calls) == 1 and len(core.client.call_log) == 1
        call, = core.client.call_log
        system_instruction, _, user_text = call
        history = _history(call)
        assert system_instruction == core.context_builder.system_instruction
        assert [role for role, _ in history] == ["user", "assistant"]
        assert history[0][1].endswith(f"第一张 {HISTORY_MEDIA_PLACEHOLDER}")
        assert history[1] == ("assistant", "ok")
        assert user_text.splitlines()[-1] == "纯文字"
        assert HISTORY_MEDIA_PLACEHOLDER not in user_text
        # raw_logs stay append-only and keep the original refs.
        assert [message.media_refs for message in core.raw_log.read_all()] == [(record.path,), (), (), ()]


def test_pending_media_is_placeholder_not_direct_read(tmp_path):
    awake = threading.Event()
    with _build_core(tmp_path, ("ok",), media=True, capabilities={MEDIA_IN_IMAGE}) as core:
        library = core.media_library
        record = library.import_bytes(_png())
        with _coordinator(core, media_library=library, gate=lambda _: awake.is_set()) as coordinator:
            coordinator.submit("先看图", [record.path])
            _wait_for(coordinator.barrier)
            assert core.client.calls == 0
            assert core.store.get_state("pending_inbox") == "1"

            awake.set()
            coordinator.submit("醒了")
            _wait_for(coordinator.barrier)

        # The merged pending row is history: plain text turn, placeholder only, zero bytes.
        assert core.client.calls == 1 and not core.client.rich_calls
        call, = core.client.call_log
        system_instruction, _, user_text = call
        history = _history(call)
        assert system_instruction == core.context_builder.system_instruction
        assert [role for role, _ in history] == ["user"]
        assert history[0][1].endswith(f"先看图 {HISTORY_MEDIA_PLACEHOLDER}")
        assert user_text.splitlines()[-1] == "醒了"
        assert core.store.get_state("pending_inbox") == "0"


# ---------------------------------------------------------------------------
# 5. Disabled state: zero library IO and byte-identical baseline.
# ---------------------------------------------------------------------------


def test_media_disabled_keeps_baseline_bytes_and_touches_no_library(tmp_path, monkeypatch, caplog):
    caplog.set_level(logging.WARNING, logger="app.session")
    results = []
    for index, inject_library in enumerate((False, True)):
        root = tmp_path / str(index)
        root.mkdir()
        with monkeypatch.context() as patch:
            patch.setattr(session_module, "gate_media", _forbidden)
            for name in ("lookup_many", "read", "read_bytes", "_read", "_reference",
                         "import_bytes", "import_file"):
                patch.setattr(MediaLibrary, name, _forbidden)
            with _build_core(root, ("  ok\n|||fine  ", "  ok\n|||fine  "), media=False) as core:
                core.raw_log.append("user", "previous <question>", ["memory/media/2020-01-01/old.png"])
                core.raw_log.append("assistant", "previous answer")
                library = MediaLibrary(root / "memory", clock=_clock) if inject_library else None
                replies = []
                with _coordinator(core, media_library=library, on_reply=replies.append) as coordinator:
                    coordinator.submit("new & <question>", ["memory/media/2020-01-01/new.png"])
                    _wait_for(coordinator.barrier)
                    coordinator.submit("第二句")
                    _wait_for(coordinator.barrier)
                results.append((
                    core.raw_log.path.read_bytes(), core.client.call_log, replies, core.stats(),
                ))
        assert not (root / "memory" / "media").exists()
    assert results[0] == results[1]
    assert _session_warnings(caplog) == []
    # The historical media row is rendered without any placeholder while media is off.
    history = _history(results[0][1][0])
    assert history[0][1].endswith("previous <question>")
    assert HISTORY_MEDIA_PLACEHOLDER not in "".join(text for _, text in history)


# ---------------------------------------------------------------------------
# 6. Coexistence with the B6 guard states.
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(("thinking", "stored"), [
    ("none", "<bubble>看好了</bubble>"),
    ("low", "看好了"),
])
def test_direct_read_coexists_with_both_guard_states(tmp_path, thinking, stored):
    with _build_core(tmp_path, ("<bubble>看好了</bubble>",), media=True,
                     capabilities={MEDIA_IN_IMAGE}, thinking=thinking) as core:
        library = core.media_library
        record = library.import_bytes(_png())
        with _coordinator(core, media_library=library) as coordinator:
            coordinator.submit("看图", [record.path])
            _wait_for(coordinator.barrier)

        assert len(core.client.rich_calls) == 1 and core.client.calls == 1
        assert core.client.rich_calls[0][2] == (_IMAGE,)
        assert core._rich_request == ()
        assert _transcript(core)[-1] == ("assistant", stored)
        # The static head never carries the thinking tier nor any media marker.
        head = core.context_builder.system_instruction
        assert "<soul>" in head and "<user_profile>" in head
        assert "thinking" not in head and HISTORY_MEDIA_PLACEHOLDER not in head


def test_guarded_rich_reply_retries_once_and_stores_only_the_safe_bubble(tmp_path, caplog):
    caplog.set_level(logging.WARNING, logger="app.core")
    replies = ("内部草稿 <bubble>未闭合", "<bubble>看好了</bubble>")
    with _build_core(tmp_path, replies, media=True, capabilities={MEDIA_IN_IMAGE},
                     thinking="low") as core:
        library = core.media_library
        record = library.import_bytes(_png())
        with _coordinator(core, media_library=library) as coordinator:
            coordinator.submit("看图", [record.path])
            _wait_for(coordinator.barrier)

        # One re-ask of the same turn, with the same media; nothing of the polluted reply is stored.
        assert len(core.client.rich_calls) == 2
        assert core.client.rich_calls[0][2] == core.client.rich_calls[1][2] == (_IMAGE,)
        assert _transcript(core)[-1] == ("assistant", "看好了")
        assert "内部草稿" not in core.raw_log.path.read_text(encoding="utf-8")
    retry_notice = "Guarded reply was fully polluted; retrying the turn once"
    core_warnings = [record.getMessage() for record in caplog.records if record.name == "app.core"]
    assert core_warnings.count(retry_notice) == 1


# ---------------------------------------------------------------------------
# 7. QQ gateway: face segments and MediaLibrary ingestion.
# ---------------------------------------------------------------------------


def _gateway(core, *, downloader=_forbidden, media_library=None):
    return QQGateway(
        core, core.config, sleep=lambda _seconds: None, rng=random.Random(7),
        ws_factory=_forbidden, downloader=downloader,
        snapshot_service=SimpleNamespace(is_configured=False), media_library=media_library,
    )


def _event(message):
    return {
        "post_type": "message", "message_type": "private", "user_id": 1, "message": message,
    }


def test_face_segment_becomes_text_placeholder_and_never_media(tmp_path):
    with _build_core(tmp_path, ("ok",), media=True, capabilities={MEDIA_IN_IMAGE}) as core:
        library = core.media_library
        gateway = _gateway(core, media_library=library)
        try:
            gateway.handle_event(json.dumps(_event([
                {"type": "text", "data": {"text": "你好"}},
                {"type": "face", "data": {"id": "14"}},
                {"type": "face", "data": {}},
                {"type": "face", "data": "not-a-dict"},
            ])))
            _wait_for(gateway.coordinator.barrier)
        finally:
            _wait_for(gateway.stop)

        user = core.raw_log.read_all()[0]
        # A face is a system emoticon ID: text marker only, no invented semantics, no image.
        assert user.text == f"你好{QQ_FACE_PLACEHOLDER}"
        assert user.media_refs == ()
        assert not core.client.rich_calls
        assert not (tmp_path / "memory" / "media").exists()


def test_gateway_image_imports_into_library_with_sanitized_index(tmp_path):
    content = _png()
    downloads = []
    with _build_core(tmp_path, ("ok", "ok", "ok"), media=True, capabilities={MEDIA_IN_IMAGE}) as core:
        library = core.media_library
        gateway = _gateway(core, downloader=lambda url: downloads.append(url) or content,
                           media_library=library)
        url = "https://example.invalid/a.jpg?rkey=SECRET-RKEY&term=2"
        encoded = base64.b64encode(content).decode("ascii")
        event = _event([
            {"type": "text", "data": {"text": "看图"}},
            {"type": "image", "data": {"url": url, "file": f"data:image/png;base64,{encoded}"}},
        ])
        try:
            gateway.handle_event(json.dumps(event))
            _wait_for(gateway.coordinator.barrier)
            gateway.handle_event(json.dumps(event))
            _wait_for(gateway.coordinator.barrier)
        finally:
            _wait_for(gateway.stop)

        digest = hashlib.sha256(content).hexdigest()
        day = datetime.fromtimestamp(_clock(), timezone.utc).date().isoformat()
        path = f"media/{day}/{digest}.png"  # Magic-number sniffing wins over the .jpg URL suffix.
        assert [message.media_refs for message in core.raw_log.read_all() if message.role == "user"] == [
            (path,), (path,),
        ]
        assert library.read_bytes(path) == content
        assert downloads == [url, url]

        index_path = tmp_path / "memory" / "media" / "index.jsonl"
        index = index_path.read_text(encoding="utf-8")
        assert len(index.splitlines()) == 1  # sha256 dedupe: one file, one append-only line.
        assert json.loads(index)["source"] == "qq"
        raw = core.raw_log.path.read_bytes()
        for token in (url, "http", "rkey", "SECRET", "base64", "data:", ".jpg", encoded):
            assert token not in index
            assert token.encode("ascii") not in raw
        assert [call[2] for call in core.client.rich_calls] == [(_IMAGE,), (_IMAGE,)]
        assert not list((tmp_path / "memory" / "media").rglob("*.jpg"))

        # The gateway ref is directly readable by a coordinator wired to the same library.
        with _coordinator(core, media_library=library) as coordinator:
            coordinator.submit("再看", [path])
            _wait_for(coordinator.barrier)
        assert core.client.rich_calls[-1][2] == (_IMAGE,)


def test_legacy_gateway_ref_without_index_is_still_direct_read(tmp_path, monkeypatch):
    class FixedDateTime(datetime):
        @classmethod
        def now(cls, tz=None):
            return cls.fromtimestamp(_clock(), tz)

    monkeypatch.setattr("app.adapters.qq_gateway.datetime", FixedDateTime)
    content = _png()
    with _build_core(tmp_path, ("ok", "ok2"), media=False, capabilities={MEDIA_IN_IMAGE}) as core:
        # Closed state: legacy extension/ref shape and ignored face segments are unchanged.
        gateway = _gateway(core, downloader=lambda _url: content)
        try:
            gateway.handle_event(json.dumps(_event([
                {"type": "text", "data": {"text": "老图"}},
                {"type": "image", "data": {"url": "https://example.invalid/a.png?rkey=LEGACY-SECRET"}},
                {"type": "face", "data": {"id": "14"}},
            ])))
            _wait_for(gateway.coordinator.barrier)
        finally:
            _wait_for(gateway.stop)

        (legacy_ref,) = core.raw_log.read_all()[0].media_refs
        day = datetime.fromtimestamp(_clock(), ZoneInfo(core.config.timezone)).date().isoformat()
        digest = hashlib.sha256(content).hexdigest()[:12]
        assert legacy_ref == f"memory/media/{day}/{digest}.png"
        assert (tmp_path / legacy_ref).read_bytes() == content
        assert _transcript(core) == [("user", "老图"), ("assistant", "ok")]
        legacy_log = core.raw_log.path.read_bytes()
        assert all(token not in legacy_log for token in (b"https://", b"rkey", b"LEGACY-SECRET"))
        assert not (tmp_path / "memory" / "media" / "index.jsonl").exists()

        # Media gets enabled later: the very same legacy ref is direct-read without any index.
        core.config = replace(core.config, media=replace(core.config.media, enabled=True))
        core.context_builder._media_placeholder = True
        library = MediaLibrary(tmp_path / "memory", clock=_clock)
        with _coordinator(core, media_library=library) as coordinator:
            coordinator.submit("再看老图", [legacy_ref])
            _wait_for(coordinator.barrier)

        rich, = core.client.rich_calls
        system_instruction, _, media, user_text = rich
        history = _history(rich)
        assert system_instruction == core.context_builder.system_instruction
        assert media == ({"kind": "image", "data": content, "mime": "image/png"},)
        assert user_text.splitlines()[-1] == "再看老图"
        assert [role for role, _ in history] == ["user", "assistant"]
        assert history[0][1].endswith(f"老图 {HISTORY_MEDIA_PLACEHOLDER}")
        assert history[1] == ("assistant", "ok")
        assert core.raw_log.path.read_bytes().startswith(legacy_log)
        assert not library.index_path.exists()  # Reading never re-creates the index.
